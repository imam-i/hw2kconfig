#!/usr/bin/env python3
"""hw2kconfig — фрагмент конфига ядра под устройства, найденные hwcollect.sh.

    hw2kconfig.py -k /usr/src/linux -d hwdump-....txt [-b .config] [-o hw.fragment]

Единственный результат — файл с CONFIG_* драйверов обнаруженных устройств и
недостающими цепочками их зависимостей, с комментариями «откуда».

Как работает:
  1. дамп:      устройство -> модули (их нашёл modprobe -R на целевой машине);
  2. Makefile:  модуль -> CONFIG_ драйвера и CONFIG_, открывающие его каталог.
                Если модуля нет (драйвер встроен в ядро целевой машины), драйвер
                ищется в исходниках: по compatible из device tree или по имени;
  3. Kconfig:   CONFIG_ -> всё, от чего он зависит и чего ещё нет в базе.

Скрипт не запускает make и не меняет конфиги; исходники ядра только читаются.
Диагностика печатается в stderr. Описание ключей: --help.
Нужна библиотека kconfiglib: при первом запуске скрипт сам ставит её в venv.
"""

import argparse
import glob
import os
import re
import subprocess
import sys
from collections import namedtuple


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


def report(title, lines):
    """Раздел диагностики в stderr; пустой раздел не печатается."""
    if lines:
        log("\n" + title)
    for line in lines:
        log("  " + line)


def split_list(text):
    return [x.strip() for x in text.split(",") if x.strip()]


def norm(name):
    """Имя модуля: '-' и '_' в именах модулей взаимозаменяемы."""
    return name.replace("-", "_") if name else name


# ══════════════════════════════════════════════════════════════ kconfiglib

def import_kconfiglib():
    """Возвращает модуль kconfiglib. Если его нет — ставит в собственный venv
    и подключает каталог пакетов этого venv. Скрипт не перезапускается, поэтому
    работает и при запуске из stdin:  curl ... | python3 - <ключи>"""
    try:
        import kconfiglib
        return kconfiglib
    except ImportError:
        pass
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    venv = os.environ.get("HW2K_VENV") or os.path.join(cache, "hw2kconfig", "venv")
    pattern = os.path.join(venv, "lib", "python*", "site-packages")
    if not glob.glob(os.path.join(pattern, "kconfiglib.py")):
        log("создаю venv с kconfiglib:", venv)
        for command in ([sys.executable, "-m", "venv", venv],
                        [os.path.join(venv, "bin", "python3"), "-m", "pip", "install", "-q", "kconfiglib"]):
            subprocess.check_call(command, stdout=sys.stderr)     # stdout нужен для «-o -»
    sys.path[:0] = glob.glob(pattern)
    import kconfiglib
    return kconfiglib


K = import_kconfiglib()
TRISTATE = (K.BOOL, K.TRISTATE)
MODULE, BUILTIN = 1, 2          # значения tristate в kconfiglib: m = 1, y = 2

# kconfiglib 14.1.0 (последний релиз, 2020) не знает синтаксиса новых ядер.
# Подменяем разбор строки так же, как это делает C-реализация в ядре:
#   transitional, modules   — атрибуты символа, для нас их можно пропустить;
#   depends on X if Y       — это то же, что depends on X || (Y = n).
_DEPENDS_IF = re.compile(r"^(\s*depends\s+on\s+)(.+?)\s+if\s+(.+?)\s*$")
_original_tokenize = K.Kconfig._tokenize


def _tokenize(self, line):
    if line.strip() in ("transitional", "modules"):
        self._line = line
        return (None,)
    m = _DEPENDS_IF.match(line.split("#", 1)[0])
    if m:
        head, dep, cond = m.groups()
        cond = f"{cond} = n" if re.fullmatch(r"\w+", cond) else f"!({cond})"
        line = f"{head}({dep}) || ({cond})\n"
    return _original_tokenize(self, line)


K.Kconfig._tokenize = _tokenize


def kernel_version(ksrc):
    """Версия исходников из начала верхнего Makefile, например 6.18.63."""
    with open(os.path.join(ksrc, "Makefile")) as f:
        found = re.findall(r"^(VERSION|PATCHLEVEL|SUBLEVEL|EXTRAVERSION)[ \t]*=(.*)$", f.read(2000), re.M)
    v = {name: value.strip() for name, value in reversed(found)}     # первое вхождение главнее
    return "{}.{}.{}{}".format(v.get("VERSION", "?"), v.get("PATCHLEVEL", "?"),
                               v.get("SUBLEVEL", "0"), v.get("EXTRAVERSION", ""))


def load_kconfig(ksrc, arch, srcarch, kver, cross, llvm):
    """Разбирает Kconfig без make: переменные, которые обычно задаёт kbuild,
    выставляем сами. Компилятор нужен самому Kconfig — он проверяет его версию."""
    tools = {"CC": ("clang", "gcc"), "LD": ("ld.lld", "ld"), "AR": ("llvm-ar", "ar"),
             "NM": ("llvm-nm", "nm"), "OBJCOPY": ("llvm-objcopy", "objcopy")}
    env = {name: llvm_tool if llvm else (cross or "") + gnu_tool
           for name, (llvm_tool, gnu_tool) in tools.items()}
    env.update(srctree=ksrc, ARCH=arch, SRCARCH=srcarch, KERNELVERSION=kver, HOSTCC="gcc",
               RUSTC="rustc", BINDGEN="bindgen", PAHOLE="pahole", PYTHON3=sys.executable,
               CLANG_FLAGS="")
    saved = dict(os.environ)
    os.environ.update(env)
    try:
        kconf = K.Kconfig(os.path.join(ksrc, "Kconfig"), warn_to_stderr=False)
    except K.KconfigError as e:
        sys.exit(f"ошибка разбора Kconfig: {e}\n(нужен рабочий компилятор {env['CC']}; "
                 "для другой архитектуры — --cross <префикс> или --llvm)")
    finally:
        os.environ.clear()
        os.environ.update(saved)
    kconf.warn = False
    return kconf


def load_base(kconf, files):
    """База, относительно которой считается «недостающее». Первый файл — полный
    конфиг, остальные накладываются на него. Без файлов база пустая: всё, о чём
    Kconfig спрашивает, выключено (как make allnoconfig)."""
    for i, path in enumerate(files):
        kconf.load_config(path, replace=(i == 0))
    if not files:
        for sym in kconf.unique_defined_syms:
            if sym.orig_type in TRISTATE:
                sym.set_value(2 if sym.is_allnoconfig_y else 0)


# ══════════════════════════════════════════════════════════════ дамп hwcollect.sh

Device = namedtuple("Device", "path subsys driver bound modules alias")


class Dump:
    """Файл от hwcollect.sh: строки с полями через TAB, первое поле — тип записи."""

    def __init__(self, path):
        self.sys = {}          # S: ключ -> значение (arch, srcarch, hostname, ...)
        self.devices = []      # D: устройства
        self.module_path = {}  # M: модуль -> путь в ядре целевой машины
        self.loaded = []       # L: загруженные модули
        self.firmware = {}     # F: модуль -> [прошивки, которые он может запросить]
        self.requested = {}    # R: прошивка, которую ядро запрашивало -> найдена ли она
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                kind, *p = [None if x == "-" else x for x in line.rstrip("\n").split("\t")]
                if kind == "S" and len(p) >= 2:
                    self.sys[p[0]] = p[1] or ""
                elif kind == "D" and len(p) >= 6:
                    modules = [norm(x) for x in (p[4] or "").split(",") if x]
                    self.devices.append(Device(p[0], p[1], p[2], norm(p[3]), modules, p[5]))
                elif kind == "M" and len(p) >= 3:
                    self.module_path[norm(p[0])] = p[2]
                elif kind == "L" and p:
                    self.loaded.append(norm(p[0]))
                elif kind == "F" and len(p) >= 2:
                    self.firmware.setdefault(norm(p[0]), []).append(p[1])
                elif kind == "R" and len(p) >= 2:
                    self.requested[p[0]] = (p[1] == "present")
        if not self.sys.get("arch") or not self.sys.get("srcarch"):
            sys.exit("в дампе нет архитектуры (S arch / S srcarch) — это файл от hwcollect.sh?")


# ══════════════════════════════════════════════════════════════ Makefile: драйвер -> CONFIG_

# Что нужно включить, чтобы драйвер собрался:
#   own   — CONFIG_ самого драйвера:            obj-$(CONFIG_FOO) += foo.o
#   gates — CONFIG_, открывающие его каталоги:  obj-$(CONFIG_BAR) += dir/
#           Список уровней (каталог, его родитель, ...). На каждом уровне —
#           варианты, из которых достаточно одного; вариант — кортеж CONFIG_.
Rule = namedtuple("Rule", "own gates")

_ASSIGN = re.compile(r"^([A-Za-z0-9_.\-]+)-([^-=:+?]+?)\s*(?:\+=|:=|\?=|=)\s*(.*)$")
_CONFIG = re.compile(r"CONFIG_([A-Za-z0-9_]+)")
_DIR_VARS = {"obj", "subdir", "core", "drivers", "libs", "net", "virt", "head"}
_SKIP_TOP_DIRS = {"tools", "Documentation", "scripts", "samples", "usr", ".git"}
_SOURCE_DIRS = ("drivers", "sound", "net", "kernel", "block", "fs", "crypto", "lib", "mm", "security")
_COMPATIBLE = re.compile(r'\.compatible\s*=\s*"([^"]+)"|_DECLARE\w*\(\s*\w+\s*,\s*"([^"]+)"')
_DRIVER_NAME = re.compile(r'\.name\s*=\s*"([^"]+)"')


class Kbuild:
    """Минимальный разбор Makefile/Kbuild и исходников ядра."""

    def __init__(self, ksrc, srcarch, is_defined):
        self.ksrc = ksrc
        self.srcarch = srcarch
        self.is_defined = is_defined   # CONFIG -> bool: есть ли он в Kconfig этой архитектуры
        self._lines = {}               # каталог -> [(переменная, [CONFIG], [слова])]
        self._objects = None           # 'foo.o' -> [(каталог, [CONFIG])]
        self._sources = None           # ({compatible: [файлы .c]}, {имя драйвера: [файлы .c]})

    def lines(self, directory):
        """Присваивания вида  var-$(CONFIG_X) += слова  из Makefile каталога."""
        if directory not in self._lines:
            paths = [os.path.join(self.ksrc, directory, name) for name in ("Kbuild", "Makefile")]
            self._lines[directory] = [x for p in paths if os.path.isfile(p) for x in self._parse(p)]
        return self._lines[directory]

    @staticmethod
    def _parse(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read().replace("\\\n", " ")
        result, conditions = [], []    # conditions: CONFIG_ из окружающих ifdef/ifeq
        for raw in text.split("\n"):
            line = re.sub(r"(?<!\\)#.*", "", raw).strip()
            if not line:
                continue
            word, rest = (line.split(None, 1) + [""])[:2]
            if word in ("ifdef", "ifeq", "ifneq", "ifndef"):
                positive = (word == "ifdef"
                            or (word == "ifeq" and re.search(r",\s*[ym]\s*\)", rest))
                            or (word == "ifneq" and re.search(r",\s*\)", rest)))
                conditions.append(_CONFIG.findall(rest) if positive else [])
            elif word == "else":
                if conditions:
                    conditions[-1] = []
            elif word == "endif":
                if conditions:
                    conditions.pop()
            else:
                m = _ASSIGN.match(line)
                if m:
                    var, selector, words = m.groups()
                    configs = _CONFIG.findall(selector) + [c for cond in conditions for c in cond]
                    result.append((var, configs, words.split()))
        return result

    def gates(self, directory):
        """Условия, без которых kbuild не зайдёт в каталог (см. Rule.gates)."""
        levels = []
        while directory:
            parent, base = os.path.dirname(directory), os.path.basename(directory)
            names = {base + "/", directory + "/"}
            variants = []
            for var, configs, words in self.lines(parent):
                if var in _DIR_VARS and names.intersection(words):
                    if not configs:        # obj-y += dir/ — каталог собирается всегда
                        variants = []
                        break
                    if tuple(configs) not in variants:
                        variants.append(tuple(configs))
            if variants:
                levels.append(variants)
            directory = parent
        return levels

    def rule(self, directory, configs):
        return Rule(list(dict.fromkeys(configs)), self.gates(directory))

    def find_near(self, directory, module):
        """Ищет 'module.o' в Makefile каталога модуля и его предков.
        -> (каталог, [CONFIG]) или None"""
        prefix = ""
        for _ in range(5):
            wanted = norm(prefix + module + ".o")
            for var, configs, words in self.lines(directory):
                if var == "obj" and any(norm(w) == wanted for w in words):
                    return directory, configs
            if not directory:
                break
            prefix = os.path.basename(directory) + "/" + prefix
            directory = os.path.dirname(directory)
        return None

    def find_anywhere(self, module):
        """Ищет 'module.o' по всему дереву -> [(каталог, [CONFIG])]"""
        if self._objects is None:
            self._objects = {}
            for root, dirs, _ in os.walk(self.ksrc):
                rel = os.path.relpath(root, self.ksrc)
                rel = "" if rel == "." else rel
                if not rel:
                    dirs[:] = [d for d in dirs if d not in _SKIP_TOP_DIRS]
                if rel.startswith("arch/") and rel.split("/")[1] != self.srcarch:
                    dirs[:] = []
                    continue
                for var, configs, words in self.lines(rel):
                    for w in words if var == "obj" else ():
                        if w.endswith(".o"):
                            self._objects.setdefault(norm(os.path.basename(w)), []).append((rel, configs))
        return self._objects.get(norm(module + ".o"), [])

    def module_rule(self, module, path):
        """Правило для модуля из дампа -> (Rule или None, пояснение, где найдено)"""
        if path:
            path = path[len("kernel/"):] if path.startswith("kernel/") else path
            if path.startswith(("extra/", "updates/", "misc/")):
                return None, "внешний модуль (не из дерева ядра): " + path
            hit = self.find_near(os.path.dirname(path), re.sub(r"\.ko.*$", "", os.path.basename(path)))
            if hit:
                return self.rule(*hit), "Makefile: " + (hit[0] or ".")
        # Пути нет или он не совпал (другая версия ядра) — ищем по имени.
        # Правила с CONFIG_ чужих архитектур (drivers/s390/...) отбрасываем.
        rules = [self.rule(d, configs) for d, configs in self.find_anywhere(module)]
        rules = [r for r in rules
                 if r.own and all(self.is_defined(c) for c in r.own)
                 and all(any(all(self.is_defined(c) for c in v) for v in level) for level in r.gates)]
        if not rules:
            return None, "не найден в Makefile/Kbuild"
        rules.sort(key=lambda r: (len(r.own), len(r.gates)))
        note = "поиск по дереву"
        if len(rules) > 1:
            note += f" ({len(rules)} вариантов, взят первый)"
        return rules[0], note

    def source_rule(self, path):
        """Правило для файла исходника (drivers/foo/bar.c) или None.
        Файл бывает объектом сам по себе:   obj-$(CONFIG_X) += bar.o
        или частью составного модуля:       foo-$(CONFIG_Y) += bar.o
                                            obj-$(CONFIG_X) += foo.o"""
        directory = os.path.dirname(path)
        obj = os.path.basename(path)[:-2] + ".o"
        lines = self.lines(directory)
        for var, configs, words in lines:
            if obj not in words:
                continue
            if var == "obj":
                return self.rule(directory, configs)
            for var2, configs2, words2 in lines:
                if var2 == "obj" and var + ".o" in words2:
                    return self.rule(directory, configs + configs2)
        return None

    def sources(self):
        """Где в исходниках упоминаются строки compatible и имена драйверов.
        -> ({compatible: [файлы .c]}, {имя драйвера: [файлы .c]})"""
        if self._sources is None:
            compatible, driver_name = {}, {}

            def remember(index, key, rel):
                if rel not in index.setdefault(key, []):
                    index[key].append(rel)

            for top in _SOURCE_DIRS + (os.path.join("arch", self.srcarch),):
                for root, _, files in os.walk(os.path.join(self.ksrc, top)):
                    for name in files:
                        if not name.endswith(".c"):
                            continue
                        path = os.path.join(root, name)
                        with open(path, encoding="utf-8", errors="replace") as f:
                            text = f.read()
                        rel = os.path.relpath(path, self.ksrc)
                        if "compatible" in text or "_DECLARE" in text:
                            for a, b in _COMPATIBLE.findall(text):
                                remember(compatible, a or b, rel)
                        if ".name" in text:
                            for driver in _DRIVER_NAME.findall(text):
                                remember(driver_name, driver, rel)
            self._sources = compatible, driver_name
        return self._sources


def compatibles_of(alias):
    """modalias устройства из device tree: of:N<имя>T<тип>C<compatible>C<compatible>...
    -> список compatible от самого точного к общему"""
    m = re.match(r"of:N.*?T.*?C(.*)$", alias or "")
    return m.group(1).split("C") if m else []


def find_rules(dump, args, kbuild):
    """Для каждого устройства из дампа находит, что нужно собрать.
    -> (rules, users): rules = {ключ: (Rule или None, пояснение)},
                       users = {ключ: [устройства]}
    Ключ — имя модуля, строка compatible или 'driver:<имя драйвера>'."""
    raw = split_list(args.exclude)
    exclude = set(raw) | {norm(x) for x in raw}
    skip = tuple(prefix + ":" for prefix in split_list(args.skip_alias))
    devices = [d for d in dump.devices if not (d.alias and skip and d.alias.startswith(skip))]

    # По модулям, которые нашёл modprobe -R на целевой машине.
    users = {}
    for dev in devices:
        names = dev.modules if not dev.bound or dev.bound in dev.modules else [dev.bound] + dev.modules
        for name in names:
            if name not in exclude:
                users.setdefault(name, []).append(dev)
    for name in dump.loaded if args.with_lsmod else ():
        if name not in exclude:
            users.setdefault(name, [])
    rules = {m: kbuild.module_rule(m, dump.module_path.get(m)) for m in users}

    # По исходникам:
    #   - по compatible: для всех устройств из device tree. Так находятся и
    #     драйверы, встроенные в ядро целевой машины, и их под-опции;
    #   - по имени драйвера: только если модуля не нашлось, а устройство
    #     настоящее (стоит на шине или описано прошивкой). Устройства, которые
    #     драйвер создаёт сам для себя (platform:имя), пропускаются.
    todo = []
    for dev in devices:
        has_module = any(rules.get(n, (None,))[0] for n in dev.modules + [dev.bound])
        real_device = dev.subsys != "platform" or (dev.alias or "").startswith(("of:", "acpi:"))
        by_name = bool(dev.driver) and not has_module and real_device and dev.subsys != "cpu"
        if compatibles_of(dev.alias) or by_name:
            todo.append((dev, by_name))
    if todo:
        log(f"поиск драйверов в исходниках ({len(todo)} устройств) ...")
        compatible, driver_name = kbuild.sources()
    for dev, by_name in todo:
        key = next((c for c in compatibles_of(dev.alias) if c in compatible), None)
        files, how = compatible.get(key, []), "compatible"
        if not files and by_name and len(driver_name.get(dev.driver, [])) == 1:
            # имя должно встречаться в одном файле, иначе это догадка
            key, files, how = "driver:" + dev.driver, driver_name[dev.driver], "имя драйвера"
        if not files or key in exclude or len(files) > 3:
            continue
        for path in files:
            rule = kbuild.source_rule(path)
            if rule and (rule.own or rule.gates):
                name = key if len(files) == 1 else f"{key} ({os.path.basename(path)})"
                rules.setdefault(name, (rule, f"{how}: {path}"))
                if dev not in users.setdefault(name, []):
                    users[name].append(dev)
    return rules, users


def rule_text(rule):
    levels = []
    for variants in rule.gates:
        names = ["+".join(v) for v in variants]
        levels.append(names[0] if len(names) == 1 else
                      "({}{})".format("|".join(names[:3]), "|…" if len(names) > 3 else ""))
    return (" ".join(rule.own) or "(obj-y)") + ("  [каталоги: " + " ".join(levels) + "]" if levels else "")


# ══════════════════════════════════════════════════════════════ Kconfig: зависимости

IMPOSSIBLE = 10 ** 6
NEVER_ENABLE = {"COMPILE_TEST", "BROKEN"}
UNDEFINED = "символ не определён в Kconfig этого ядра/архитектуры"

# Цель: что включить и на каком уровне. who — ключ из find_rules или "--extra".
Goal = namedtuple("Goal", "name need rule who")


class Resolver:
    """Включает символ Kconfig вместе с тем, от чего он зависит.
    Работает прямо над загруженной конфигурацией kconfiglib."""

    def __init__(self, kconf, forbidden):
        self.kconf = kconf
        self.forbidden = forbidden   # символы, явно выключенные в файле платформы
        self.changed = {}            # символ, которому задано значение -> цель, ради которой
        self.problems = {}           # символ -> почему не удалось включить
        self.goal = None             # цель, которая включается сейчас
        self._in_progress = set()

    def cost(self, expr, need):
        """Сколько символов придётся включить, чтобы выражение стало >= need.
        Нужна, чтобы в A || B выбрать ветку попроще."""
        if K.expr_value(expr) >= need:
            return 0
        if expr.__class__ is tuple and expr[0] == K.NOT:
            return IMPOSSIBLE              # «выключить X» автоматически не делаем
        total = 0
        for item in K.expr_items(expr):
            if item.__class__ is K.Choice:
                total += 5
            elif item.is_constant or item.tri_value >= need:
                continue
            elif item.name in NEVER_ENABLE or item.name in self.forbidden or not item.nodes:
                return IMPOSSIBLE
            else:
                total += 1 if any(n.prompt for n in item.nodes) else 20
        return total

    def satisfy(self, expr, need):
        """Добивается, чтобы выражение (depends on ...) стало >= need."""
        if K.expr_value(expr) >= need:
            for item in K.expr_items(expr):       # уже выполнено: закрепляем default-значения
                if item.__class__ is K.Symbol and not item.is_constant and item.tri_value:
                    self._pin_default(item)
        elif expr.__class__ is K.Symbol:
            self.enable(expr, need)
        elif expr.__class__ is K.Choice:
            self.satisfy(expr.direct_dep, need)
        elif expr[0] == K.AND:
            self.satisfy(expr[1], need)
            self.satisfy(expr[2], need)
        elif expr[0] == K.OR:
            for branch in sorted(K.split_expr(expr, K.OR), key=lambda b: self.cost(b, need)):
                if self.cost(branch, need) < IMPOSSIBLE:
                    self.satisfy(branch, need)
                if K.expr_value(expr) >= need:
                    break
        elif expr[1].__class__ is K.Symbol:
            y, m, n = self.kconf.y, self.kconf.m, self.kconf.n
            wanted = {(K.EQUAL, y): BUILTIN, (K.EQUAL, m): MODULE, (K.UNEQUAL, n): MODULE}
            if (expr[0], expr[2]) in wanted:                  # X = y, X = m, X != n
                self.enable(expr[1], wanted[expr[0], expr[2]])
        # остальное (!X, X < Y, ...) требует что-то выключить — не трогаем

    def enable(self, sym, need):
        """Делает sym >= need (MODULE или BUILTIN). -> получилось ли"""
        if sym.is_constant:
            return sym.tri_value >= need
        if sym.tri_value >= need:
            self._pin_default(sym)
            return True
        problem = ("выключено в файле платформы" if sym.name in self.forbidden else
                   f"тип {K.TYPE_TO_STR[sym.type]} — не bool/tristate" if sym.type not in TRISTATE else
                   UNDEFINED if not sym.nodes else None)
        if problem:
            self.problems.setdefault(sym.name, problem)
        if problem or sym.name in self._in_progress:      # второе — циклическая зависимость
            return False
        self._in_progress.add(sym.name)
        self.satisfy(sym.direct_dep, need)
        prompts = [n.prompt for n in sym.nodes if n.prompt]
        if sym.choice is not None:
            # вариант выбора: открываем сам выбор и берём этот вариант
            self.satisfy(sym.choice.direct_dep, need)
            if sym.choice.nodes and sym.choice.nodes[0].prompt:
                self.satisfy(sym.choice.nodes[0].prompt[1], need)
            self._set(sym, 2)
        elif prompts:
            # символ с вопросом в menuconfig: открываем вопрос («prompt ... if УСЛОВИЕ») и отвечаем
            self.satisfy(prompts[0][1], need)
            only_builtin = MODULE not in sym.assignable and BUILTIN in sym.assignable
            as_module = sym.type == K.TRISTATE and need == MODULE and not only_builtin
            self._set(sym, "m" if as_module else "y")
        else:
            # символ без вопроса: значение дают только его default (или чей-то select)
            for value, condition in sym.defaults:
                if self.cost(condition, MODULE) >= IMPOSSIBLE:
                    continue
                self.satisfy(condition, MODULE)
                if K.expr_value(condition) and K.expr_value(value) < need:
                    self.satisfy(value, need)
                if sym.tri_value >= need:
                    break
        self._in_progress.discard(sym.name)
        if sym.tri_value < need:
            self.problems.setdefault(sym.name, self._explain(sym))
        return sym.tri_value >= need

    def _pin_default(self, sym):
        """Значение уже подходит, но взято из default, а не задано явно —
        записываем его: при сборке конфига через allnoconfig всё, что не
        указано, выключается независимо от default."""
        if sym.user_value is None and sym.visibility and sym.type in TRISTATE:
            self._set(sym, sym.tri_value)

    def _set(self, sym, value):
        sym.set_value(value)
        self.changed.setdefault(sym.name, self.goal)

    def _explain(self, sym):
        def show(item):
            if item.__class__ is K.Symbol and not item.is_constant:
                return f"{item.name}[{item.str_value or '?'}]"
            return K.standard_sc_expr_str(item)

        reasons = []
        if K.expr_value(sym.direct_dep) == 0:
            reasons.append("depends on " + K.expr_str(sym.direct_dep, show))
        prompts = [n.prompt for n in sym.nodes if n.prompt]
        if not prompts:
            selectors = sorted(s.name for s in K.expr_items(sym.rev_dep)
                               if s.__class__ is K.Symbol and not s.is_constant)
            reasons.append("нет prompt — включается только через select"
                           + (" ({})".format(", ".join(selectors[:6])) if selectors else ""))
        elif K.expr_value(prompts[0][1]) == 0:
            reasons.append("prompt if " + K.expr_str(prompts[0][1], show))
        return "; ".join(reasons) or "значение не достигнуто"

    # ---- цели

    def enable_name(self, name, need):
        sym = self.kconf.syms.get(name)
        if sym is None or not sym.nodes:
            self.problems.setdefault(name, UNDEFINED)
        else:
            self.enable(sym, need)

    def is_on(self, name, need=MODULE):
        return name in self.kconf.syms and self.kconf.syms[name].tri_value >= need

    def is_open(self, level):
        """Открыт ли каталог хотя бы одним вариантом."""
        return any(all(self.is_on(c) for c in variant) for variant in level)

    def variant_cost(self, variant):
        syms = self.kconf.syms
        return sum(self.cost(syms[c], MODULE) if c in syms else IMPOSSIBLE for c in variant)

    def run(self, goals, want_modules):
        """Включает все цели. -> {что не удалось: (уровень, [кому нужно])}"""
        if want_modules:
            self.goal = "MODULES"
            self.enable(self.kconf.modules, BUILTIN)
        for _ in range(3):      # повтор: поздние изменения (choice и т.п.) могут сбить ранние
            for goal in goals:
                self.goal = goal.name
                # сначала сам драйвер: его зависимости обычно уже открывают каталоги
                for name in goal.rule.own:
                    self.enable_name(name, goal.need)
                for level in goal.rule.gates:
                    if not self.is_open(level):
                        cheapest = min(level, key=self.variant_cost)
                        if self.variant_cost(cheapest) < IMPOSSIBLE:
                            for name in cheapest:
                                self.enable_name(name, MODULE)
        failed = {}
        for goal in goals:
            for name in goal.rule.own:
                if not self.is_on(name, goal.need):
                    failed.setdefault(name, (goal.need, []))[1].append(goal.who)
            for level in goal.rule.gates:
                if not self.is_open(level):
                    label = "каталог: " + "|".join("+".join(v) for v in level[:4])
                    failed.setdefault(label, (MODULE, []))[1].append(goal.who)
        return failed


def make_goals(rules, args):
    builtin = {norm(x) for x in split_list(args.builtin)}
    goals = []
    for key, (rule, _) in rules.items():
        if rule and (rule.own or rule.gates):
            need = BUILTIN if (args.mode == "y" or key in builtin) else MODULE
            goals.append(Goal(rule.own[-1] if rule.own else rule.gates[0][0][-1], need, rule, key))
    for item in split_list(args.extra):                 # --extra EXT4_FS=y,VFAT_FS=m
        name, _, value = item.partition("=")
        name = name.replace("CONFIG_", "")
        goals.append(Goal(name, BUILTIN if value in ("", "y") else MODULE, Rule([name], []), "--extra"))
    return goals


def firmware_for_builtin(dump, goals):
    """Прошивки, которые нужно вшить в ядро: драйвер в ядре запрашивает их
    раньше, чем смонтирован корень. -> ({файл: [модули]}, точен ли список)"""
    builtin = [g.who for g in goals if g.need == BUILTIN]
    result = {}
    if dump.sys.get("firmware_log") != "yes":
        # журнала запросов нет: берём всё, что драйверы в ядре могут запросить
        for module in builtin:
            for name in dump.firmware.get(module, []):
                result.setdefault(name, []).append(module)
        return result, False
    # точно: только то, что ядро реально загрузило на этой машине
    for name, present in dump.requested.items():
        owners = [m for m, files in dump.firmware.items() if name in files]
        users = [m for m in owners if m in builtin]
        if present and builtin and (users or not owners):
            result[name] = users
    return result, True


def explicit_off(kconf):
    """Выключает всё, о чём Kconfig теперь спрашивает, а ответа ни в базе, ни во
    фрагменте нет. -> имена выключенных символов. Это то же, что делает
    allnoconfig; нужно, когда фрагмент сливают через olddefconfig, который
    вместо «нет» подставляет значения по умолчанию или из чужого конфига."""
    touched = []
    while True:
        # Повторяем: пока выключен не весь набор, часть символов удерживают
        # чужие select, а выключение одних открывает вопросы о других.
        batch = [sym for sym in kconf.unique_defined_syms
                 if sym.type in TRISTATE and sym.user_value is None
                 and sym.choice is None and sym.visibility and not sym.is_allnoconfig_y]
        if not batch:
            break
        for sym in batch:
            sym.set_value(0)
        touched += batch
    # В файл идёт минимум. Строка не нужна, если:
    #   - значение осталось: символ удерживает select нужного драйвера;
    #   - символ снова невидим: выключен его родитель, и строки о родителе
    #     достаточно — вопрос о дочерней опции уже не возникнет.
    return [sym.name for sym in touched if sym.tri_value == 0 and sym.visibility]


def only_needed_off(kconf, names, dist_config, base_files, added):
    """Сокращает список выключения до строк, без которых результат изменился бы.
    Воспроизводит то, что сделает olddefconfig: исходный (дистрибутивный)
    конфиг, поверх него база и фрагмент, — и оставляет только те опции,
    которые при этом оказались бы включены."""
    kconf.load_config(dist_config)
    for path in base_files:
        kconf.load_config(path, replace=False)
    for name, (value, _) in added.items():
        kconf.syms[name].set_value(value.strip('"'))
    needed = set()
    while True:
        # повторяем: выключение одной опции может открыть вопрос о другой
        new = [n for n in names if n not in needed and kconf.syms[n].tri_value]
        if not new:
            return [n for n in names if n in needed]
        for name in new:
            kconf.syms[name].set_value(0)
        needed.update(new)


# ══════════════════════════════════════════════════════════════ результат

def shorten(text, limit=72):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def config_line(name, value):
    return f"# CONFIG_{name} is not set" if value == "n" else f"CONFIG_{name}={value}"


def fragment_text(header, added, goals, users, notes):
    """added: {CONFIG: (значение, цель)} в порядке включения.
    notes: {цель: [строки комментария]} — для групп, которые не от устройств."""
    groups = {}                     # цель -> [(CONFIG, значение)]
    for name, (value, goal_name) in added.items():
        groups.setdefault(goal_name, []).append((name, value))
    out = list(header)
    for goal_name, options in groups.items():
        who = list(dict.fromkeys(g.who for g in goals if g.name == goal_name))
        out += ["", f"# -- {goal_name}" + (" <- " + ", ".join(who) if who else "")]
        shown = {}                  # до трёх разных устройств на группу
        for dev in (d for key in who for d in users.get(key, [])):
            if len(shown) < 3:
                shown.setdefault((dev.subsys, dev.alias),
                                 f"#    {dev.subsys or '?'}: {shorten(dev.alias or dev.path)}")
        out += list(shown.values())
        out += ["#    " + note for note in notes.get(goal_name, [])]
        out += [config_line(name, value) for name, value in options]
    return "\n".join(out) + "\n"


def parse_args():
    ap = argparse.ArgumentParser(
        description="Фрагмент конфига ядра (CONFIG_*) под устройства из дампа hwcollect.sh")
    arg = ap.add_argument
    arg("-k", "--ksrc", default="/usr/src/linux", help="исходники ядра (по умолчанию /usr/src/linux)")
    arg("-d", "--dump", required=True, help="файл от hwcollect.sh")
    arg("-o", "--out", default="hw.fragment", help="файл результата (по умолчанию hw.fragment; '-' = stdout)")
    arg("-b", "--base", action="append", default=[],
        help="готовый базовый конфиг (только читается): во фрагмент попадает лишь то, чего в нём нет. "
             "Без него база пустая, как allnoconfig. Можно повторять: следующие файлы "
             "(platform.config) накладываются на первый, а выключенное в них не включается")
    arg("--explicit-off", action="store_true",
        help="дописать «# CONFIG_X is not set» для того, что стало доступно, но не нужно. Нужно, "
             "если фрагмент сливают через olddefconfig (merge_config.sh без -n, ebuild gentoo-kernel)")
    arg("--dist-config", metavar="ФАЙЛ",
        help="вместе с --explicit-off: конфиг, с которого начинается слияние (дистрибутивный). "
             "Тогда остаются только строки, без которых опция включилась бы")
    arg("-m", "--mode", choices=("y", "m"), default="y", help="драйверы в ядро (y, по умолчанию) или модулями (m)")
    arg("--builtin", default="", help="только для -m m: эти модули всё же собрать в ядро (y): nvme,ahci")
    arg("--exclude", default="", help="модули, которые не включать, через запятую")
    arg("--skip-alias", default="", help="префиксы modalias, которые пропустить: cpu,dmi")
    arg("--with-lsmod", action="store_true", help="добавить ВСЕ загруженные модули целевой машины")
    arg("--extra", default="", help="доп. символы: EXT4_FS=y,VFAT_FS=m (с цепочками зависимостей)")
    arg("--cross", help="префикс кросс-компилятора: aarch64-linux-gnu-")
    arg("--llvm", action="store_true", help="использовать clang вместо gcc")
    arg("-v", "--verbose", action="store_true", help="подробности в stderr: драйвер -> CONFIG, устройства без драйвера")
    return ap.parse_args()


def main():
    args = parse_args()
    dump = Dump(args.dump)
    arch, srcarch = dump.sys["arch"], dump.sys["srcarch"]
    ksrc = os.path.abspath(args.ksrc)
    if not os.path.isfile(os.path.join(ksrc, "Kconfig")):
        sys.exit(f"{ksrc} — не похоже на исходники ядра")
    if not os.path.isdir(os.path.join(ksrc, "arch", srcarch)):
        sys.exit(f"в исходниках нет arch/{srcarch}")
    for path in args.base + ([args.dist_config] if args.dist_config else []):
        if not os.path.isfile(path):
            sys.exit(f"нет файла: {path}")
    kver = kernel_version(ksrc)
    target = f"{dump.sys.get('hostname')} ({dump.sys.get('uname_m')})"
    base_name = " + ".join(args.base) or "пустая (allnoconfig)"
    log(f"цель: {target}, ARCH={arch}; ядро {kver}")

    kconf = load_kconfig(ksrc, arch, srcarch, kver, args.cross, args.llvm)
    load_base(kconf, args.base)
    base_values = {sym.name: sym.str_value for sym in kconf.unique_defined_syms}
    # что в базе задано явно, а не получилось из значения по умолчанию
    base_explicit = {sym.name for sym in kconf.unique_defined_syms if sym.user_value is not None}
    log(f"база: {base_name}")

    # 1-2. устройства -> драйверы -> CONFIG_ (дамп, Makefile, исходники)
    kbuild = Kbuild(ksrc, srcarch, lambda c: c in kconf.syms and bool(kconf.syms[c].nodes))
    rules, users = find_rules(dump, args, kbuild)
    found = {id(dev) for key, (rule, _) in rules.items() if rule for dev in users.get(key, [])}
    orphans = [dev for dev in dump.devices
               if id(dev) not in found and (dev.alias or dev.driver) and dev.subsys != "cpu"]

    # 3. CONFIG_ -> зависимости (Kconfig). Драйвер, выключенный в файле платформы
    # (второй и следующие -b), не включаем: так в platform.config выбирают один
    # из нескольких драйверов устройства.
    forbidden = set()
    for path in args.base[1:]:
        with open(path, encoding="utf-8", errors="replace") as f:
            forbidden.update(re.findall(r"^# CONFIG_(\w+) is not set", f.read(), re.M))
    goals = make_goals(rules, args)
    skipped = [g for g in goals if forbidden.intersection(g.rule.own)]
    goals = [g for g in goals if g not in skipped]
    resolver = Resolver(kconf, forbidden)
    failed = resolver.run(goals, want_modules=(args.mode == "m"))

    # 4. прошивки драйверов, собранных в ядро -> CONFIG_EXTRA_FIRMWARE
    firmware, firmware_exact = firmware_for_builtin(dump, goals)
    notes = {}
    if firmware:
        extra = kconf.syms["EXTRA_FIRMWARE"]
        resolver.goal = extra.name
        resolver.enable(kconf.syms["FW_LOADER"], BUILTIN)
        extra.set_value(" ".join(dict.fromkeys(extra.str_value.split() + sorted(firmware))))
        resolver.changed[extra.name] = extra.name
        notes[extra.name] = ["прошивки вшиваются в ядро; файлы берутся из CONFIG_EXTRA_FIRMWARE_DIR"] + [
            f"{', '.join(owners) or 'запрошено ядром'}: {name}" for name, owners in sorted(firmware.items())]

    # фрагмент: только то, чего нет в базе
    added = {}
    for name, goal_name in resolver.changed.items():
        sym = kconf.syms[name]
        if sym.str_value != base_values.get(name) or name not in base_explicit:
            value = f'"{sym.str_value}"' if sym.orig_type == K.STRING else sym.str_value
            added[name] = (value, goal_name)
    header = [f"# hw2kconfig: {target}, ARCH={arch}, исходники {kver}", f"# база: {base_name}"]
    text = fragment_text(header, added, goals, users, notes)
    switched_off = explicit_off(kconf) if args.explicit_off else []
    possible = len(switched_off)
    if switched_off and args.dist_config:
        switched_off = only_needed_off(kconf, switched_off, args.dist_config, args.base, added)
    if switched_off:
        text += "\n# -- Стало доступно, но не нужно: выключено явно (--explicit-off)\n"
        text += "".join(config_line(name, "n") + "\n" for name in switched_off)
    if args.out == "-":
        sys.stdout.write(text)
    else:
        with open(args.out, "w") as f:
            f.write(text)

    # диагностика — только в stderr
    unmapped = [key for key, (rule, _) in rules.items() if not rule]
    if args.verbose:
        report("модуль -> CONFIG:", [f"{key:26} {rule_text(rule) if rule else '?'}  ({note})"
                                     for key, (rule, note) in rules.items()])
        report("устройства, для которых драйвер не найден:",
               [f"{d.subsys or '?':10} {d.driver or '-':20} {shorten(d.alias or d.path, 80)}" for d in orphans])
    report("пропущено — выключено в файле платформы:", [f"{g.who:26} CONFIG_{g.name}" for g in skipped])
    report("модули, для которых CONFIG_ не найден в исходниках:", [f"{key:26} {rules[key][1]}" for key in unmapped])
    if firmware:
        fw_dir = kconf.syms["EXTRA_FIRMWARE_DIR"].str_value or "/lib/firmware"
        absent = [name for name in sorted(firmware) if not os.path.isfile(os.path.join(fw_dir, name))]
        report(f"прошивки в CONFIG_EXTRA_FIRMWARE: {len(firmware)}",
               ([] if firmware_exact else ["в дампе нет журнала запросов прошивок, поэтому взято всё, что драйверы",
                                           "могут запросить; лишние файлы уберите вручную"])
               + ([f"нет на этой машине в {fw_dir} (сборка ядра без них не пройдёт):"] if absent else [])
               + ["  " + name for name in absent])
    report("НЕ УДАЛОСЬ включить:",
           [line for name, (need, who) in failed.items() for line in (
               "{}{} (нужно {}; для {})".format("" if name.startswith("каталог") else "CONFIG_", name,
                                                "y" if need == BUILTIN else "m", ", ".join(who[:4])),
               "    " + resolver.problems.get(name, ""))
            if line.strip()])
    log("\n{}: {} CONFIG_ (модулей {}, без CONFIG_ {}, не включено {}, устройств без драйвера {})".format(
        "stdout" if args.out == "-" else args.out, len(added), len(rules), len(unmapped),
        len(failed), len(orphans)))
    if args.explicit_off:
        log(f"явно выключено: {len(switched_off)}" +
            (f" (из {possible} возможных: остальные выключены и в {args.dist_config})"
             if args.dist_config else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
