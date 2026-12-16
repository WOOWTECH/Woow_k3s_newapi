#!/usr/bin/env bash
# Purpose-specific staging key only. The secret is read at a terminal, never as an argument.
set -euo pipefail
set +x
set +a
unset tp_key
umask 077
[[ "$#" == 0 && -t 0 ]] || { echo '請在自己的互動式終端執行，勿透過聊天傳送任何憑證。' >&2; exit 2; }
context=woow-k3s
namespace=paas-stg-system
name=woow-token-plan-stg-1216
kubectl --context "$context" -n "$namespace" auth can-i create secrets >/dev/null
existing="$(kubectl --context "$context" -n "$namespace" get secret "$name" --ignore-not-found -o name)"
[[ -z "$existing" ]] || { echo '已有同名 Secret，停止以避免覆寫。' >&2; exit 2; }
trap 'unset tp_key' EXIT
echo '請確認已建立全新 woow-token-plan-stg-1216，限額 US$0.03、不重設、不使用 BYOK。'
IFS= read -r -p '確認控制台名稱、額度與 BYOK 已停用後，輸入上述專用名稱以確認 ' confirmed
[[ "$confirmed" == "$name" ]] || { echo '未建立，尚未確認金鑰用途。' >&2; exit 2; }
IFS= read -s -r -p '在此貼上專用測試金鑰（不回顯） ' tp_key
echo
[[ "$tp_key" =~ ^sk-or-v1-[A-Za-z0-9_-]{40,160}$ ]] || { echo '未建立，格式不符。' >&2; exit 2; }
printf %s "$tp_key" | python3 -I -B -c '
import sys,json,base64
print(json.dumps(dict(apiVersion="v1",kind="Secret",immutable=True,type="Opaque",
    metadata=dict(namespace="paas-stg-system",name="woow-token-plan-stg-1216",labels={"woowtech.io/purpose":"token-plan-stg"}),
    data={"operator-confirmed":base64.b64encode(b"fresh-capped-no-byok-v1").decode("ascii"),"api-key":base64.b64encode(sys.stdin.buffer.read()).decode("ascii")})))
' | kubectl --context "$context" -n "$namespace" create -f - -o name 2>/dev/null || {
    echo '無法建立，請檢查 context 與建立權限。' >&2
    exit 1
}
unset tp_key
echo '已建立。只需通知專用測試金鑰已就緒。'
