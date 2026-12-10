#!/bin/sh
# hwcollect.sh — сбор сведений об устройствах целевой машины.
#
#   sh hwcollect.sh [выходной_файл]
#
# Запускать от root на целевой машине, загруженной с ядром, где устройства
# работают (Gentoo minimal LiveCD, ядро производителя платы). Скрипт только
# читает /sys, /proc и /lib/modules.
#
# Результат — один текстовый файл: запись на строку, поля через TAB,
# пустое поле — "-". Первое поле — тип записи:
#   S  ключ значение                            система и архитектура
#   D  путь шина драйвер модуль модули modalias устройство (путь от /sys/devices)
#   M  модуль module|builtin путь               где модуль лежит в этом ядре
#   L  модуль                                   загруженный модуль
#   F  модуль файл                              прошивка, которую модуль может запросить
#   R  файл present|missing                     прошивка, которую ядро реально запрашивало

set -u
LC_ALL=C
export LC_ALL

T=$(printf '\t')
KREL=$(uname -r)
MACH=$(uname -m)
MODDIR=/lib/modules/$KREL
HOST=$(cat /proc/sys/kernel/hostname 2>/dev/null || echo host)
OUT=${1:-hwdump-$HOST-$MACH-$(date +%Y%m%d-%H%M%S).txt}

S() { printf 'S\t%s\t%s\n' "$1" "${2:--}"; }
link_name() { l=$(readlink "$1" 2>/dev/null); printf '%s' "${l##*/}"; }

# ---- архитектура: uname -m -> ARCH (make ARCH=...) и SRCARCH (каталог arch/)
case $MACH in
    x86_64)          ARCH=x86_64    SRCARCH=x86 ;;
    i?86)            ARCH=i386      SRCARCH=x86 ;;
    aarch64|arm64)   ARCH=arm64     SRCARCH=arm64 ;;
    arm*)            ARCH=arm       SRCARCH=arm ;;
    riscv64|riscv32) ARCH=riscv     SRCARCH=riscv ;;
    ppc64*|ppc)      ARCH=powerpc   SRCARCH=powerpc ;;
    s390x)           ARCH=s390      SRCARCH=s390 ;;
    loongarch64)     ARCH=loongarch SRCARCH=loongarch ;;
    mips*)           ARCH=mips      SRCARCH=mips ;;
    sparc64)         ARCH=sparc     SRCARCH=sparc ;;
    *)               ARCH=$MACH     SRCARCH=$MACH ;;
esac
case $(printf '\001\000' | od -An -tu2 | tr -d ' \n') in
    1)   ENDIAN=little ;;
    256) ENDIAN=big ;;
    *)   ENDIAN=unknown ;;
esac
if [ -d /sys/firmware/efi ]; then FW=uefi
elif [ -d /proc/device-tree ]; then FW=devicetree
else FW=bios
fi

# ---- прошивки, которые ядро запрашивало. Ядра Gentoo
# (CONFIG_GENTOO_PRINT_FIRMWARE_INFO) пишут в журнал "Loading firmware: имя".
# FWLOG=yes значит, что журнал ведётся и список полон, даже если он пуст.
FWREQ=$(dmesg 2>/dev/null | sed -n 's/.*Loading firmware: //p' | sort -u)
if [ -n "$FWREQ" ] || zcat /proc/config.gz 2>/dev/null | grep -q '^CONFIG_GENTOO_PRINT_FIRMWARE_INFO=y'
then FWLOG=yes
else FWLOG=no
fi

# ---- S: система
{
    printf '# hw2kconfig dump\n'
    S format 1
    S date "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    S hostname "$HOST"
    S uname_m "$MACH"
    S arch "$ARCH"
    S srcarch "$SRCARCH"
    S bits "$(getconf LONG_BIT 2>/dev/null)"
    S endian "$ENDIAN"
    S kernel_release "$KREL"
    S firmware "$FW"
    S acpi "$([ -d /sys/firmware/acpi ] && echo yes || echo no)"
    S ncpus "$(grep -c '^processor' /proc/cpuinfo 2>/dev/null)"
    S mem_kb "$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null)"
    if [ -d /proc/device-tree ]; then
        S dt_model "$(tr '\0' ' ' 2>/dev/null < /proc/device-tree/model)"
        S dt_compatible "$(tr '\0' ' ' 2>/dev/null < /proc/device-tree/compatible)"
    fi
    for f in sys_vendor product_name board_vendor board_name; do
        [ -r /sys/class/dmi/id/$f ] && S "dmi_$f" "$(cat /sys/class/dmi/id/$f 2>/dev/null)"
    done
    # первый блок /proc/cpuinfo (cpu 0): модель, флаги и т.п.
    awk -F'\t*: ?' '/^$/{exit} NF>=2 { k=$1; gsub(/[^A-Za-z0-9_]+/,"_",k);
        printf "S\tcpu_%s\t%s\n", tolower(k), ($2==""?"-":$2) }' /proc/cpuinfo 2>/dev/null
    S firmware_log "$FWLOG"
} > "$OUT"

# ---- D: устройства. Устройство — каталог, где есть modalias или привязанный драйвер.
find /sys/devices \( -name modalias -type f -o -name driver -type l \) 2>/dev/null |
    sed 's,/[^/]*$,,' | sort -u |
while IFS= read -r d; do
    alias=$(cat "$d/modalias" 2>/dev/null | tr -d '\t\n')
    # У устройств из device tree на некоторых шинах (MDIO и др.) modalias нет.
    # Составляем его из узла device tree в том же формате: of:N<имя>T<тип>C<compatible>...
    if [ -z "$alias" ] && [ -r "$d/of_node/compatible" ]; then
        node=$(basename "$(readlink -f "$d/of_node")")
        alias="of:N${node%%@*}T(null)$(tr '\0' '\n' < "$d/of_node/compatible" | sed 's/^/C/' | tr -d '\n\t')"
    fi
    subsys=$(link_name "$d/subsystem")
    driver=$(link_name "$d/driver")
    bound=$(link_name "$d/driver/module")
    mods=
    [ -n "$alias" ] && mods=$(modprobe -R "$alias" 2>/dev/null | sort -u | paste -sd, -)
    printf 'D\t%s\t%s\t%s\t%s\t%s\t%s\n' "${d#/sys/devices/}" \
        "${subsys:--}" "${driver:--}" "${bound:--}" "${mods:--}" "${alias:--}"
done >> "$OUT"

# ---- M: где лежат модули, упомянутые в D, и загруженные модули.
# Имя модуля берётся из пути в modules.dep (файлы .ko) и modules.builtin (встроенные).
LOADED=$(awk '{print $1}' /proc/modules 2>/dev/null | sort -u)
{
    awk -F"$T" '$1=="D" { if ($5!="-") print $5
                          if ($6!="-") { n=split($6,a,","); for (i=1;i<=n;i++) print a[i] } }' "$OUT"
    printf '%s\n' "$LOADED"
} | tr - _ | sed 's/^/@/' | awk '
    /^@/ { want[substr($0, 2)]; next }
    { path = $0; sub(/:.*/, "", path)
      name = path; sub(/.*\//, "", name); sub(/\.ko.*$/, "", name); gsub(/-/, "_", name)
      if (name in want)
          print "M\t" name "\t" (FILENAME ~ /builtin$/ ? "builtin" : "module") "\t" path }
' - $(ls "$MODDIR/modules.dep" "$MODDIR/modules.builtin" 2>/dev/null) |
    sort -t"$T" -u -k2,2 >> "$OUT"

# ---- L: загруженные модули
[ -n "$LOADED" ] && printf '%s\n' "$LOADED" | sed 's/^/L\t/' >> "$OUT"

# ---- F: прошивки, объявленные в модулях
awk -F"$T" '$1=="M"{print $2}' "$OUT" | while IFS= read -r m; do
    modinfo -F firmware "$m" 2>/dev/null | sed "s|^|F$T$m$T|"
done >> "$OUT"

# ---- R: запрошенные прошивки. Запись в журнале есть и для неудачного запроса,
# поэтому проверяем, что файл существует.
fw_present() {
    for dir in /lib/firmware/updates /lib/firmware; do
        for ext in "" .xz .zst .gz; do
            [ -e "$dir/$1$ext" ] && return 0
        done
    done
    return 1
}
[ -n "$FWREQ" ] && printf '%s\n' "$FWREQ" | while IFS= read -r f; do
    if fw_present "$f"; then state=present; else state=missing; fi
    printf 'R\t%s\t%s\n' "$f" "$state"
done >> "$OUT"

# ---- итог
awk -F"$T" -v head="arch: $MACH (ARCH=$ARCH), firmware: $FW, kernel: $KREL" -v fwlog="$FWLOG" -v out="$OUT" '
    $1=="D" { dev++; if ($5!="-" || $6!="-") found++; else if ($7!="-") orphan++ }
    $1=="R" && $3=="present" { fw++ }
    END { print head
          printf "устройств: %d, с драйвером/модулем: %d, modalias без модуля: %d\n", dev, found, orphan
          printf "прошивок запрошено ядром: %d (журнал запросов: %s)\n", fw, fwlog
          print "результат: " out }' "$OUT" >&2
