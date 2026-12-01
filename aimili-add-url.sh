#!/bin/bash
# aimili-add-url — add node source URLs for AimiliVPN's URL sync.
#
#   aimili-add-url <url> [more urls...]   append link(s), then sync now
#   aimili-add-url --list                 show the current links
#
# Links live in NODE_SOURCE_URLS inside /etc/default/aimilivpn
# (space separated). Duplicates are skipped. The sync itself is done
# by aimili-node-url-sync.service (add_nodes_from_url.py).
ENV_FILE="${AIMILI_ENV_FILE:-/etc/default/aimilivpn}"

if [ "${1:-}" = "--list" ] || [ $# -eq 0 ]; then
    grep '^NODE_SOURCE_URLS=' "$ENV_FILE" 2>/dev/null || echo 'NODE_SOURCE_URLS=""'
    [ $# -eq 0 ] && echo "用法: aimili-add-url <链接> [更多链接...]"
    exit 0
fi

cur="$(grep '^NODE_SOURCE_URLS=' "$ENV_FILE" 2>/dev/null | head -1 | sed 's/^NODE_SOURCE_URLS=//; s/^"//; s/"$//')"
for u in "$@"; do
    case " $cur " in
        *" $u "*) echo "已存在，跳过: $u" ;;
        *) cur="${cur:+$cur }$u"; echo "已添加: $u" ;;
    esac
done

grep -v '^NODE_SOURCE_URLS=' "$ENV_FILE" > "$ENV_FILE.tmp" 2>/dev/null || true
echo "NODE_SOURCE_URLS=\"$cur\"" >> "$ENV_FILE.tmp"
mv "$ENV_FILE.tmp" "$ENV_FILE"
echo "当前全部链接: $cur"

if systemctl start --no-block aimili-node-url-sync.service 2>/dev/null; then
    echo "已开始同步。看进度: journalctl -u aimili-node-url-sync -f （Ctrl+C 只停止看，不影响同步）"
else
    echo "已保存，下一次定时同步（每天凌晨 3:15）会自动带上。"
fi
