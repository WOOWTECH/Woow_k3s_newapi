# new-api 維運手冊

適用：release `newapi`、namespace `new-api`、網址 <https://newapi.woowtech.io>。

同一個 chart 另有兩套：staging（`new-api-stg`，見〈staging〉），以及 Apporo 那套（`new-api-apporo`、<https://newapi.apporo.ai>、`deploy/apporo-k3s.yaml`），和正式站的差異與安裝順序見 [APPORO-K3S.md](APPORO-K3S.md)。下面的指令用在 Apporo 時，namespace 換成 `new-api-apporo`。

改 WOOW 的 values、chart 或映像的 PR 不必同時改 Apporo 的檔案，也不會因為 Apporo 變紅（負責人 2026-11-17 決定）：Apporo 的檢查全部在 CI 最後的「Apporo checks」步驟（`scripts/apporo_checks.py`），只改 WOOW 的 PR 一律只印警告，連 Apporo 的檔案因此 render 不出來也一樣；只有動到 Apporo 檔案（路徑含 `apporo`）的 PR 才嚴格檢查。CI 裡 WOOW 的步驟不跑任何 Apporo 的檢查（細節見 APPORO-K3S.md〈CI 與檢查〉）。目前沒有東西會自動把 Apporo 的 values 拉回來，Apporo 另開 PR 跟上（APPORO-K3S.md〈CI 與檢查〉〈跟著 WOOW 改〉）。

> **NA-04 正式一般寫入暫停中：** `newapi_admin.py --target prod` 的 `apply-settings`、`apply-pricing`、非 dry-run 的 `apply-channels` 及任何非 GET 的 `call` 一律在寫入前拒絕，原始 GET 也限 `/api/status`、`/api/option/`、`/api/pricing`、`/api/channel/` 四條已確認唯讀路徑，沒有覆寫參數。唯一限定例外是 `display-settings --apply`：只接受 PAT、已知目標與 rc.44，固定修正 `CUSTOM`／`32` 兩項顯示值，無法帶入任何價格設定，預設不加 `--apply` 只預覽；見 [NA04-DISPLAY-SETTINGS.md](NA04-DISPLAY-SETTINGS.md)。正式站即使尚未開 2FA 也禁止 `--creds`，以免登入產生 session。下方正式套用與回滾命令是尚未開放的流程紀錄，不能照抄執行。須先有負責人／法務定稿、AI 分頁公告、全體受影響者可信寄信回執、七天成熟、現價與受眾重核，以及覆蓋 console／直接 API／其他腳本的全寫入者互鎖，再另行審核受信任的調價流程。這支 CLI 的拒絕只保護它自己，不代表服務端已有互鎖；staging 寫入與正式唯讀對帳仍可使用。

## 機密資料放哪裡

| 東西 | 位置 | 注意 |
|---|---|---|
| `SESSION_SECRET`、`CRYPTO_SECRET`、DB／Valkey 密碼 | Secret `newapi-secrets`（chart 第一次安裝產生，`resource-policy: keep`） | 換 `SESSION_SECRET` 會讓所有人登出 |
| Cloudflare connector token | Secret `newapi-cloudflared`（`scripts/cf-tunnel.sh tunnel` 寫入） | 不進 repo |
| root 帳密 | 安裝者本機 `~/.config/newapi/root-credentials`（0600） | 第一次登入後到個人設定開 2FA；之後維運不再用密碼登入 |
| 維運用 root PAT（`nap_…`） | 負責人本機 0600 檔（例：`~/.config/newapi/pat-ops`），以 `newapi_admin.py --token-file` 帶入 | 每次工作另建、只勾要用的權限、1 天到期；用完在個人設定撤掉並刪檔（〈設定即程式碼〉）。stg 也一樣另建，不借代理的 OP（〈staging〉） |
| `get-options --snapshot` 快照 | 負責人本機（例：`~/.config/newapi-backups/`），0600；工具拒絕寫進本 repo、不覆寫既有檔 | 沒有 token、secret、key 類的值，但有 SMTP 帳號、合規確認 IP 等，不要外流 |
| Cloudflare API token | 只在執行 `cf-tunnel.sh` 時以 `CF_API_TOKEN_FILE` 指向的暫存檔 | 用完刪檔 |

**new-api 把使用者 API key、渠道（上游）key、TOTP secret 都以明文存在 DB。** 備份 PVC
`newapi-backup` 與任何 `pg_dump` 檔都要當機密資料處理；NA-07 新增獨立 age 加密軌，
原每日明文備份在還原驗收前保持 active，
私鑰只由負責人離線保存，啟用 gate 見〈資料保留、備份與還原〉。

## 第一次安裝

```bash
kubectl create ns new-api
kubectl label ns new-api app.kubernetes.io/part-of=woow-k3s-newapi
export CF_API_TOKEN_FILE=/path/to/token   # 0600，用完刪
scripts/cf-tunnel.sh tunnel                # tunnel woow-k3s-new-api + ingress + Secret
helm upgrade --install newapi ./chart -n new-api -f deploy/woow-k3s.yaml --wait
kubectl -n new-api port-forward svc/newapi 3300:3000 &
NEWAPI_ROOT_USER=<管理員帳號> NEWAPI_PUBLIC_URL=https://newapi.woowtech.io scripts/bootstrap-root.sh http://127.0.0.1:3300
A="scripts/newapi_admin.py --base http://127.0.0.1:3300 --token-file ~/.config/newapi/pat-ops --target prod"   # 先由負責人建立唯讀 PAT
# 正式設定／價格／渠道套用目前被 CLI 拒絕；通過 NA-04 核可流程前不得執行。
$A get-options --snapshot ~/.config/newapi-backups/prod-before-<日期>.json
$A verify-settings deploy/settings.json  # 唯讀；套用前預期會報出差異
helm test newapi -n new-api
scripts/cf-tunnel.sh dns                   # 這一步之後網址才對外
kubectl apply -f deploy/litellm-from-newapi-ingress.yaml   # LiteLLM 那邊放行 new-api
```

`/api/setup` 是匿名、先到先得：**DNS 必須在 bootstrap-root.sh 之後才建。**

全新安裝的 `ServerAddress` 還是預設值，工具認不出是哪個站；即使指定 `--target prod`，目前正式寫入仍被拒絕。第一次安裝的後續設定必須等受信任的正式流程完成。

## 設定即程式碼

系統選項、價格與渠道都以本 repo 為準；目前只可在 staging 套用，正式站先做唯讀對帳。不要在後台繞過正式寫入暫停點。

| 檔案 | 內容 | 套用 |
|---|---|---|
| `deploy/settings.json`（stg 再疊 `deploy/settings-stg.json`，後面的檔案優先） | 系統選項；`_` 開頭的 key 是註解 | `apply-settings` |
| `deploy/pricing/pricing-plan.json` | 模型清單（`api`、`member`（member-six 的 4 個短名，倍率固定寫在 `build_pricing.py`）、`internal`；LiteLLM 成本 0、不賣的列在 `unpriced`；免費試用的兩個自架 Qwen 已隨試用移除，不在 plan 裡）與倍率，`scripts/build_pricing.py` 由 LiteLLM 成本產生 | `apply-pricing` |
| `deploy/pricing/channels.json` | 渠道（分組、用 plan 的哪份模型清單、選填的 `param_override`）；沒有 `free` 分組的渠道；LiteLLM 金鑰不在檔案裡 | `apply-channels` |

目前重點：

- 關閉所有自助註冊與第三方登入（帳號只由 PaaS 開）
- 新使用者、邀請、簽到贈額全部為 0／關閉（GHSA-8r8v 計費溢位要先有餘額才打得動）
- 關閉效能保護（它讀整台節點的 CPU／記憶體／磁碟，節點忙時會讓所有請求 503）
- 不重試（`RetryTimes` 0，FASTLANE C14：重送上游可能重複扣點；與 stg 相同）、預扣倍率 1.6（`quota_setting.pre_consume_multiplier`，rc.53 起才有這個 key）、自動停用／恢復渠道（恢復只在定時渠道測試或〔測試所有渠道〕裡發生，而定時測試沒開：停用的渠道要手動啟用，見〈已知限制〉）
- 關閉 JS 任務外掛（外掛讀得到渠道 key）
- 加價、分組（免費試用已移除，沒有 `free` 分組）、限流與顯示單位：見〈PaaS 依賴的設定不變量〉

### 用 PAT 操作（正式站一律如此）

正式站即使 root 尚未開 2FA，CLI 也拒絕 `--creds`，因為登入會建立 session 並消耗發行額度。root 開 2FA 後密碼登入本身也會停在二次驗證。`newapi_admin.py --token-file` 使用 root 的個人存取權杖（PAT），不走密碼登入。

1. 瀏覽器以 root 登入 → 個人設定 → 存取權杖 → 新增：名稱例如 `ops-<日期>`、**1 天到期**（N21），只勾這次要用的權限：

   | 指令 | 權限 |
   |---|---|
   | `get-options`、`verify-settings` | `option:read` |
   | `apply-settings`、`apply-pricing`（目前僅 staging 可執行） | `option:read`、`option:write` |
   | `display-settings`（固定兩項顯示值；預設預覽） | `option:read`；加 `--apply` 才需 `option:write`，僅 PAT |
   | `apply-channels --dry-run`（渠道漂移檢查） | `channel:read` |
   | `apply-channels`（目前僅 staging 可執行） | `channel:read`、`channel:sensitive_write`（加 `--update` 時再加 `channel:write`；`--rekey` 兩個都要） |

2. 權杖只顯示一次，直接存成 0600 檔（不進 shell history、不印在畫面上）。工具只接受權限 0600、內容只有一行 `nap_…` 的檔案：

   ```bash
   umask 077; read -rsp 'PAT: ' t; echo; printf '%s\n' "$t" > ~/.config/newapi/pat-ops; unset t
   ```

3. port-forward 之後依序執行：

   ```bash
   kubectl -n new-api port-forward svc/newapi 3300:3000 &
   A="scripts/newapi_admin.py --base http://127.0.0.1:3300 --token-file ~/.config/newapi/pat-ops --target prod"
   $A get-options --snapshot ~/.config/newapi-backups/prod-before-$(date +%Y%m%d-%H%M).json   # 回滾依據
   # 正式站 apply-settings／apply-pricing／apply-channels 目前全部被拒絕。
   $A verify-settings deploy/settings.json    # 唯讀；未套用時差異是預期結果
   ```

4. 做完到個人設定撤掉這把 PAT（或等它 1 天後自動過期），再 `shred -u ~/.config/newapi/pat-ops`。

工具不替你選站台（NA-02 審查：舊版不給參數時會讀 `~/.config/newapi/root-credentials` 的 `url=`，直接以 prod root 登入公開網址）：

- 每個連線的指令都要 `--base` 與一種帳密（`--token-file` 或 `--creds`），沒有預設值。
- 會寫入的指令（`apply-settings`、`apply-pricing`、`apply-channels` 不加 `--dry-run`、`call` 非 GET）先印出 `target: <base> (new-api <版本>, ServerAddress <值> -> prod|stg)`，再要求 `--target stg|prod`：和伺服器的 `ServerAddress`（匿名 `/api/status`）或公開的 `--base` 對不上就拒絕。`--target prod` 時拒絕 `deploy/settings-stg.json`；要寫入的 `ServerAddress` 不是該站網址也拒絕（stg 只套 `settings.json` 會把 stg 改成正式站網址）。
- `--creds` 的 `url=` 是哪個站，密碼就只送那個站：伺服器的 `ServerAddress` 是另一個站、或 `--target` 不同，就不登入。帳密檔也必須是 0600。
- `--base` 只能是 new-api 本身的 origin：遇到任何轉址就中止，不會跟著轉（urllib 會把 `Authorization` 一起帶到轉址目標，例如 Cloudflare Access 的登入頁）；`http://` 只接受 `127.0.0.1`、`::1`、`localhost`（port-forward），其他主機一律 https；不讀 `HTTP(S)_PROXY`。
- 密碼登入每次都會開一個 new-api 登入 session；工具結束時（成功或失敗）用 `DELETE /api/user/sessions/<sid>` 撤掉。rc.44 每個帳號最多 50 個有效 session、24 小時內最多發 100 個（`service/auth_session.go`；撤掉只減少有效數，不減少發出數），超過就是 409 `AUTH_SESSION_LIMIT`／429 `AUTH_SESSION_ISSUANCE_LIMIT`，root 連後台都登不進去。stg 常跑的檢查請用 PAT（〈staging〉）。

各指令的細節：

以下 `apply-*` 與非 GET `call` 的正式站說明保留作為未來流程參考；目前 CLI 一律拒絕，回滾也須先由負責人走獨立核准的事故程序。`--target stg` 的既有開發／驗證流程不受影響。

- `get-options --snapshot <檔>`：寫出 0600 的 JSON（`{key: 現值}` 加上 `_snapshot` 中繼資料：主機、版本、`ServerAddress`、濾掉的 key），不覆寫既有檔、拒絕寫進本 repo。token、secret、key 類的值不會出現：伺服器端 GetOptions 本來就不回（`controller/option.go`），工具再依 key 名稱與值的樣子過濾一次，濾掉的 key 列在 `_snapshot.redacted`。`CompletionRatioMeta`（計算值）與 `group_ratio_setting.group_ratio`、`group_ratio_setting.group_group_ratio`（rc.44 啟動時匯出的內建預設值）一律不進快照，列在 `_snapshot.excluded`，`apply-settings` 也拒絕任何含有這兩個 key 的檔案：它們和實際生效的分組倍率是同一份 map，寫入其中一個會把生效中的加價換成 `{"default":1,…}`、拿掉 free 分組並存進 DB，`GroupRatio` 選項卻還顯示 1.3（`setting/ratio_setting/group_ratio.go:31-49`）。檢查金鑰外洩要用 `grep -cP '(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20}' <檔>` 與 `grep -c 'nap_' <檔>`（LiteLLM 金鑰含 `-`、`_`），不要只 grep `sk-`：new-api 內建的 `SparkDesk-*` 模型名稱含 `sk-` 字樣，單純 `grep sk-` 會有 1 行。
- **回滾**：快照本身就是設定檔。照 `deploy/settings.json` 的 key 全部寫回：`$A apply-settings --only-keys-of deploy/settings.json <快照>`（快照裡沒有的 key，例如之後才加進 settings.json 的，印 `skip` 跳過，不會中止）；只還原幾個：`$A apply-settings --only ModelRequestRateLimitCount,GroupRatio <快照>`。兩者都不給會被拒絕（不要把 200 多個選項整包寫回）。`apply-settings --snapshot <檔>` 會先快照、再套用。NA-04 套用後要整個退回：

  ```bash
  $A apply-settings --only-keys-of deploy/settings.json ~/.config/newapi-backups/prod-before-<時間>.json
  $A apply-settings --only ModelRatio,CompletionRatio,CacheRatio,ModelPrice ~/.config/newapi-backups/pricing-before-<主機>-<時間>.json
  # 渠道：套用前的 `apply-channels --dry-run` 輸出就是原本的差異；在後台改回，或用舊版 channels.json 跑 apply-channels --update
  $A verify-settings deploy/settings.json   # 退回後預期失敗在剛退回的值，確認只有這些
  ```

- `apply-pricing`：先把 `ModelRatio`、`CompletionRatio`、`CacheRatio`、`ModelPrice` 的現值存到 `~/.config/newapi-backups/pricing-before-<主機>-<時間>.json`，再把 plan 併進去（plan 以外的模型不動）；plan 裡的模型若有固定價格（`ModelPrice` 會蓋過倍率）一併移除。值都已經一樣就不寫。
- `apply-channels`：以渠道名稱對應，**先算好全部要做的事（建立、更新、漂移），需要金鑰的話先讀金鑰並檢查格式，然後才寫**；建立排在更新前面，所以中途失敗也不會讓某個分組沒有渠道。建立時才需要 LiteLLM 金鑰（`--key-file <0600 檔>`、`--key-file -` 從 stdin、或 `--key-env <變數名>`，加 `--key-alias` 寫進備註；金鑰不會印出、不進 repo）。（免費渠道與它的專用金鑰選項 `--free-key-*` 已隨免費試用移除。）已存在的渠道要換金鑰用 `--update --rekey`（可加 `--group <分組>` 只動那個分組的渠道）。已存在的比對類型、base URL、分組、模型、測試模型、`param_override`、`auto_ban`、權重、優先序，不同就列出 `DRIFT` 並 exit 1；加 `--update` 才改回檔案的樣子（只送這些欄位，沒有 `--rekey` 時金鑰不動）。`--dry-run` 什麼都不寫，漂移或缺渠道（`MISSING`）都 exit 1，有給金鑰就一併檢查；`--with-internal` 才處理 ChatGPT 訂閱的內部測試渠道；同名渠道有兩個以上時拒絕動手。
- **渠道漂移檢查**：`verify-settings` 不讀渠道設定（`param_override`、base URL、渠道是否存在），所以和 `verify-settings` 一起跑 `$A apply-channels --dry-run`（只要 `channel:read`；exit 0 才算一致）。
- `verify-settings`：唯讀，只發三個請求（匿名 `/api/status`、`GET /api/option/`、`GET /api/pricing`，都在 GA 桶，不吃 CT 桶）。比對設定檔每個 key 的現值、〈PaaS 依賴的設定不變量〉、plan 的倍率（以及沒有固定價格、沒有 `billing_setting.billing_mode` 計費公式蓋過 plan 的模型），以及各分組實際提供哪些模型、價格是否大於 0；任何一項不符 exit 1，只印 key 名稱與值，不印任何憑證；`-v` 連通過的也列出、`--no-plan` 略過 plan 的價格與渠道比對。`--offline` 只檢查檔案本身與 `chart/values.yaml` 的版本釘選（CI 每個 PR 都跑）。
- `call METHOD PATH [JSON]`：輸出預設遮罩（像金鑰的值，以及名稱是 token、secret、password、api_key、key 的欄位）；`--raw` 才原樣印出，會先在 stderr 警告。非 GET 一樣要 `--target`。
- 調價（`GroupRatio` 或 plan 的倍率）目前只可在 PR 與 staging 驗證；正式站的 `apply-settings`／`apply-pricing` 被 deny-only 守門拒絕。未來的正式寫入須先完成公告、逐人寄信、七天成熟和獨立全寫入者互鎖，再由負責人另行核可；`verify-settings` 仍可唯讀執行。
- 密碼登入（`--creds`）只允許 staging（root 刻意不開 2FA）使用；正式站不論 2FA 狀態皆須 `--token-file`。原始 `call GET` 對正式站只允許上述四條已確認唯讀 API，避免有寫入副作用的 GET。

## PaaS 依賴的設定不變量

PaaS「AI 模型」分頁假設 new-api 長這個樣子。依 DESIGN §4.4 I8，PaaS 定期讀匿名 `/api/status`（每 5 分鐘）與 OP（root 名下只有 `option:read` 的 PAT）讀到的 `GET /api/option/`（每小時），不符就 fail closed：停止開通、建金鑰、點數轉換與轉換 worker，`/api/llm/models` 顯示維護中（既有金鑰照常可用，N17）。清單只有一份：`scripts/newapi_admin.py` 的 `INVARIANTS`、`STATUS_C22`、`STATUS_RUNTIME`，DESIGN §7.1 照抄並標出 PaaS 檢查哪幾項（`status.version` 只有 `verify-settings` 檢查，PaaS 不檢查，免得每次升版都讓分頁進維護）。

| 範圍 | key（rc.44 `GET /api/option/` 的實際名稱） | 必須是 | 為什麼 |
|---|---|---|---|
| 分組 | `UserUsableGroups` | key 剛好 `default` | `internal` 不能讓一般帳號選；`free` 已隨免費試用移除（PROD-ALIGN D，正式站 2026-12-26 P7） |
| | `GroupRatio` | `default` = 1；不得有 `free`；任何分組都不得為 0 | member-six（Odoo `llm_pricing_profile` member-six-20261222-v1）要求 1，否則 fail closed；加價（成本 ×1.24）在 plan `member` 的模型倍率裡（原 D5 的 1.3 已不用）；倍率 0 的分組等於免費 |
| | `GroupGroupRatio` | `{}` | `/api/pricing` 與計費都會套用它 |
| | `group_ratio_setting.group_special_usable_group` | 只有 `-:` 移除項（`deploy/settings.json` 為 `{}`） | 新增項會讓某個使用者分組多選得到一個分組；原本的 `free_blocked`（LLM-10 試用備援）已隨免費試用移除 |
| 計費 | `quota_setting.enable_free_model_pre_consume` | `false` | 維持原值；因此倍率 0 的模型對所有人都免費，付費分組只能提供有價格的模型 |
| | `quota_setting.trust_quota_usd` | `0` | 每個付費請求都先預扣，壓低透支 |
| 限流（rc.44） | `ModelRequestRateLimitEnabled`、`ModelRequestRateLimitDurationMinutes` | `true`、`1` | 以分鐘計的每人上限 |
| | `ModelRequestRateLimitCount` | `0` | 沒有覆寫的分組不碰總量桶（rc.44 各分組共用同一個計數 key） |
| | `ModelRequestRateLimitGroup` | `{}`，或只覆寫 `default` 且 `default` = `[60, 60]` | 每人每分鐘 60 次（PROD-ALIGN §4.1 #21，與 stg 相同）；正式站寫入（PROD-ALIGN B4）之前宣告值是 `{}`（`deploy/settings.json` 的 `_comment_ratelimit`） |
| 帳號與贈額 | `RegisterEnabled`、`QuotaForNewUser`、`QuotaForInviter`、`QuotaForInvitee` | `false`、`0`、`0`、`0` | 帳號與額度只經 PaaS |
| | `checkin_setting.enabled` | `false` | 簽到加的額度記成 type 4，對帳掃不到 |
| | `payment_setting.compliance_confirmed` | `false` | 兌換碼、訂閱、儲值、邀請返利都靠它開；一般設定 API 寫不進去，只檢查不套用 |
| 紀錄 | `LogConsumeEnabled`、`DataExportEnabled` | `true`、`true` | 用量頁、圖表、對帳 |
| 其他 | `SelfUseModeEnabled` | `false` | 沒定價的模型要被拒絕 |
| | `HeaderNavModules` | `rankings: false`、`pricing.requireAuth: true` | D8 |
| | `ExposeRatioEnabled` | `false` | `/api/ratio_config` 維持 403 |
| | `general_setting.quota_display_type`、`general_setting.custom_currency_exchange_rate` | `CUSTOM`、`32` | 錯誤訊息顯示「點」（N10） |

另外檢查：

- 匿名 `/api/status`（I2 契約 C22）：`quota_per_unit=500000`、`password_login_enabled=true`、`turnstile_check=false`、`password_login_encryption_enabled=false`、`enable_batch_update=false`、`enable_data_export=true`、`register_enabled=false`、`self_use_mode_enabled=false`。`verify-settings` 再比對 `quota_display_type`、`custom_currency_exchange_rate`、`checkin_enabled` 的實際生效值（選項清單不一定跟記憶體同步，例如 `DisplayInCurrencyEnabled` 只改記憶體裡的顯示類型）與 `version`。
- `GET /api/pricing`：**實際生效的**分組倍率（`group_ratio`）default 1、沒有 free；可選分組剛好 default；每個分組提供的每個模型價格都大於 0（`ModelRatio` 或 `ModelPrice` 是 0 的模型，rc.44 在任何分組都當免費模型、不計費，`relay/helper/price.go`；所以 plan 不賣 LiteLLM 成本 0 的模型，列在 `pricing-plan.json` 的 `unpriced`）；沒有任何模型由 `free` 分組提供；plan 的付費模型都由 `default` 提供（付費渠道被自動停用時這一項也會失敗）。
- 這個回應是以呼叫者的身分算的：rc.44 會把呼叫者自己的分組（描述 `User group`）加進 `usable_group`、並套用 `GroupGroupRatio[呼叫者的分組]`。`verify-settings` 忽略前者；後者因為 `GroupGroupRatio` 必須是空的而不影響。所以結果等於分組 `default` 的租戶看到的樣子（PaaS 的租戶都在 `default`，I7）。
- plan 的模型不得有 `ModelPrice` 固定價格，也不得在 `billing_setting.billing_mode` 設計費公式（`tiered_expr` 會整個蓋過倍率；rc.44 內建的公式只有 `gpt-6-astra`、`gpt-image-2*` 這些不在 plan 的名稱）。
- **生效的倍率以 `/api/pricing` 的 `group_ratio` 為準**，不是選項清單。不要讀 `group_ratio_setting.group_ratio`、`group_ratio_setting.group_group_ratio`：rc.44 啟動時匯出的是內建預設值（`{"default":1,"svip":1,"vip":1}`、`{"vip":{"edit_this":0.9}}`），不會跟著 `GroupRatio`／`GroupGroupRatio` 改（stg 2026-10-17 實測）；更不要寫它們（見〈設定即程式碼〉的 `get-options --snapshot`）：寫了以後選項清單照樣顯示宣告值，只有 `/api/pricing` 看得出來。PaaS 的 I8 也要比對 `/api/pricing` 的 `group_ratio`（DESIGN §7.1）。

**改之前先通知 PaaS**：上表任何一項（含加價、匯率、限流、分組）要改，順序是：

1. 先在 PaaS（`woow_paas_platform`）開 issue／PR，讓 PaaS 端的檢查值、價目換算與畫面文案一起改，並約好套用時間；漲價要提前 7 天公告。
2. 本 repo 在同一個 PR 改 `deploy/settings.json`（或 `deploy/pricing/`）與 `scripts/newapi_admin.py` 的不變量；CI 的 `verify-settings --offline` 會擋下只改了一半的 PR。
3. 在約好的時間套用，`verify-settings` exit 0 之後通知 PaaS。

沒先通知就改，PaaS 會在下一次檢查時把整個 AI 模型分頁轉成維護中。

**升版**：伺服器的 `version` 不等於 `INVARIANTS_FOR_VERSION`（目前 `v1.0.0-rc.53`；2026-12-27 chart 預設映像升 rc.53 時重審）時，`verify-settings` 一律失敗：限流的不變量只在這個版本驗證過。CI 的 `verify-settings --offline` 也會在 `chart/values.yaml` 的 `newapi.image.tag` 不等於 `INVARIANTS_FOR_VERSION` 時失敗，所以升版 PR 一定要連同不變量一起審。步驟見下一節〈升版〉。

## 升版

1. 看上游 release notes 與 <https://github.com/QuantumNous/new-api/security/advisories>
2. `scripts/verify-image.sh vX.Y.Z` → 把 tag＋digest 寫進 `chart/values.yaml`；同一個 PR 從新 tag 重新複製
   `common/limiter/lua/rate_limit.lua` 到 `chart/files/newapi-rate-limit.lua`，並把它的 `sha1sum` 寫進
   `valkey.rateLimitScriptSha1`（CI 會比對）。原因：new-api 的令牌桶限流器每個行程只 `SCRIPT LOAD` 一次、之後只用
   `EVALSHA`，Valkey 重啟會清空腳本快取，免費試用等有分組次數上限的請求會一直回 500
   `rate_limit_check_failed`，直到 new-api 重啟；chart 讓 Valkey 每次啟動都載入同一份腳本來補救（NA-03 F11，
   上游 rc.45／main 仍是同一份腳本與同樣的寫法）
3. 審不變量與 PaaS 契約（同一個 PR）：
   - 重看 DESIGN §7.1 的 I8 清單，以及 I2 契約〔PROV〕§6.3 的 C01–C27。在 new-api 原始碼對下面這些檔做
     `git diff vOLD vNEW -- <檔案>`，有變更就逐條對照 C01–C27／F01–F12 與下表的代理政策：
     - 〔PROV〕§6.3 的 21 個：`router/api-router.go`、`middleware/access_token_routes.go`、`middleware/auth.go`、
       `middleware/rate-limit.go`、`service/access_token_scope.go`、`service/security_verification.go`、
       `service/auth_token.go`、`service/auth_session.go`、`controller/access_token.go`、
       `controller/secure_verification.go`、`controller/auth_session.go`、`controller/user.go`、
       `controller/user_quota.go`、`controller/token.go`、`controller/log.go`、`controller/usedata.go`、
       `model/token.go`、`model/log.go`、`model/user.go`、`model/user_access_token.go`、`common/init.go`
     - 另外 4 個：`model/user_quota_adjustment.go`（`subtract` 可以扣成負數、`override` 蓋掉讀寫之間的消耗、
       錢包上限）、`common/trusted_proxies.go`（**`TRUSTED_PROXIES` 空字串＝預設信任 127/8、10/8、172.16/12…，
       不是「不信任」**；`none` 才是）、`middleware/model-rate-limit.go`（F03–F07、F12 的計數 key）、
       `common/gin.go`（錯誤信封 `message_key`／`code`）
   - 代理 body 政策依賴的 new-api 欄位與路由（`woow_paas_platform:extra/newapi-proxy/newapi_proxy/policy.py`、
     `app.py`）；上面的 diff 動到其中任何一個，代理要一起改、一起過 gate：

     | 代理規則 | 依賴的 new-api 欄位／路由 | new-api 原始碼 |
     |---|---|---|
     | `POST /api/user/manage` 只收 `{id, action, mode, value}`、`action=add_quota`、`mode=add`、`value` 1–156,250,000 | `ManageRequest` 的 `id/action/mode/value`；`add_quota` 分支；`subtract`／`override` 的語意 | `controller/user.go` `ManageUser`、`controller/user_quota.go`、`model/user_quota_adjustment.go` |
     | add_quota 預檢：AP `GET /api/user/{id}` 的 `id`、`username`（前綴）、`role == 1`、`group == default`；`record not found` → `manage_not_found` | `GET /api/user/:id` 回應欄位與錯誤字串；對同級以上角色的拒絕訊息 | `controller/user.go` `GetUser`、`model/user.go` `GetUserById` |
     | `POST /api/user/` 只收 `{username, password, display_name, role}`、`role=1`、前綴帳號、`PaaS <n>`、密碼 32–128 | 建帳號欄位；role 1 不需 proof；`group`／`remark` 被忽略；不回 id | `controller/user.go` `CreateUser`、`model/user.go`（validate） |
     | `PUT /api/user/` 不在白名單 | 整筆覆寫四欄、改分組遞增 auth_version | `controller/user.go` `UpdateUser`、`model/user.go` `EditWithTx` |
     | `POST /api/token/` 只收 §3.3 的 10 個欄位（含 `allow_user_quota_query:false`）、名稱 `wp_<n>_xxxx`、`group` 只能 default／free、free 只能兩個 Qwen 且 `remain_quota=1` | token 欄位名稱；`allow_user_quota_query`（main 新增、新 key 預設 true） | `controller/token.go` `AddToken`／`UpdateToken`、`model/token.go` |
     | reveal 預檢：`GET /api/token/{id}` 的 `id`、`name`（`reveal_name`）、`created_time` 在 120 秒內（`reveal_window`）；`record not found` → `reveal_not_found` | token item 的 `id/name/created_time`；`POST /api/token/:id/key` 路由 | `controller/token.go`、`model/token.go` |
     | login／verify／建 PAT 只收固定欄位；verify 只收 password、UP scope 子集、`expires_at` now+1h–92 天；PAT 名稱 `woow-paas-up-<n>-<YYYYMMDDHHMM>` | 三個請求的欄位與 context schema；PAT 到期至少 1 小時 | `controller/user.go` `Login`、`controller/secure_verification.go`、`service/security_verification.go`、`controller/access_token.go` |
     | 預檢把帶 `code` 或 `message_key` 的拒絕原樣轉回（`X-Woow-Proxy-Precheck`） | 錯誤信封 | `common/gin.go`、`middleware/auth.go` |
     | 覆寫 XFF、AP `.0.1`／OP `.0.3`／租戶合成 IP | `TRUSTED_PROXIES` 與 gin 的 ClientIP；`last_used_ip`、session `ip` | `common/trusted_proxies.go`、`middleware/auth.go`、`service/auth_session.go` |

   - 在同一個 PR 把 `scripts/newapi_admin.py` 的 `INVARIANTS_FOR_VERSION` 改成新版本（沒改 CI 就是紅的）。升到含 `45fbb149f`（各分組分開計數）的 release 時：契約測試先確認 Redis key 變成 `rateLimit:<uid>:free`，再照 `_comment_ratelimit` 改 `deploy/settings.json` 的限流值，並改寫 `rate-limit-group`、`rate-limit-count` 這兩個不變量與 `test_upgrade_values_fail_on_rc44`（新值在 rc.44 規則下本來就會失敗）。
   - 有任何不變量或 PaaS 依賴的值要改，先照〈PaaS 依賴的設定不變量〉通知 PaaS（PaaS 的 I8 清單一起改），約好套用時間。
4. 先在 stg 升：`helm upgrade newapi ./chart -n new-api-stg -f deploy/woow-k3s-stg.yaml --wait`，再依序跑下面三個，**都要過才往下**：
   - **NA-03 契約測試（升版 gate）**：`tests/contract/` 的 C01–C27、F01–F12、X01–X09 在 stg 全綠。完整步驟、
     每個檔案與 env 的意思見 `tests/contract/README.md`；這裡是一次 gate 的全部指令（套件自己 port-forward
     `svc/newapi` 與 `svc/newapi-proxy`，所有 kubectl 命令都是 `-n new-api-stg`）：

     ```bash
     export NEWAPI_CONTRACT_TARGET=stg NEWAPI_CONTRACT_KUBECTL=kubectl
     export NEWAPI_CONTRACT_ADMIN_PAT_FILE=~/.config/newapi-stg/pat-contract       # root：user:read、user:write、log:read（不要借代理的 AP/OP）
     export NEWAPI_CONTRACT_SETTINGS_PAT_FILE=~/.config/newapi-stg/pat-settings    # root：option:read、option:write
     export NEWAPI_CONTRACT_ADMIN_CREDS_FILE=~/.config/newapi-stg/root-credentials # url= 必須是 stg
     # 兩把簽章金鑰只進變數：先在這個 shell 貼上〈簽章金鑰的函式〉那一段（只定義函式，不讀也不改任何東西）。
     # 不要整段複製〈輪替：簽章金鑰〉：函式後面就是輪替的步驟。cur() 不讓 kubectl 格式化 Secret，讀不到就停。
     WOOW_NEWAPI_PROXY_AUTH_CRON=$(cur paas-stg-system paas-stg-newapi-proxy-client cron) &&
       WOOW_NEWAPI_PROXY_AUTH_WEB=$(cur paas-stg-system paas-stg-newapi-proxy-client web) &&
       export WOOW_NEWAPI_PROXY_AUTH_CRON WOOW_NEWAPI_PROXY_AUTH_WEB
     export NEWAPI_CONTRACT_PAID_MODEL=<最便宜的付費模型> NEWAPI_CONTRACT_RECORD_DIR=tests/contract/fixtures

     # (1) 主 run：不影響別人，約 60–80 分鐘（大多在等 CT 視窗與限流桶回滿）
     NEWAPI_CONTRACT_REPORT=/tmp/na03-main.json pytest tests/contract
     # (2) disruptive 視窗：先通知負責人並約時間——會重啟 Valkey（F11）、殺一個代理 pod（X09）、
     #     打 200 並發到共用 LiteLLM（F10）。免費試用移除後（PR-1）F 測試不再改全站設定
     NEWAPI_CONTRACT_DISRUPTIVE=1 NEWAPI_CONTRACT_F10_CONFIRM=1 NEWAPI_CONTRACT_F10_MODEL=<輸出價最高的模型> \
       NEWAPI_CONTRACT_REPORT=/tmp/na03-disruptive.json pytest tests/contract -m disruptive
     #     X06「上游關閉」：stg 停 1–2 分鐘
     kubectl -n new-api-stg scale deploy/newapi-master --replicas=0
     NEWAPI_CONTRACT_UPSTREAM_DOWN=1 NEWAPI_CONTRACT_REPORT=/tmp/na03-down.json pytest tests/contract -m upstream_down
     kubectl -n new-api-stg scale deploy/newapi-master --replicas=1 && kubectl -n new-api-stg rollout status deploy/newapi-master
     # (3) C23 的 429：最後、單獨跑；127.0.0.1 的 CT 桶會被打滿最多 20 分鐘（所有 port-forward 使用者都不能登入／reveal）
     NEWAPI_CONTRACT_CT_EXHAUST=1 NEWAPI_CONTRACT_REPORT=/tmp/na03-c23.json pytest tests/contract -m ct_exhaust
     # (4) 合併、判定、commit 進同一個升版 PR（CI 的 contract gate 找這個檔，digest 要完全一致）
     python3 -m tests.contract.report merge /tmp/na03.json /tmp/na03-main.json /tmp/na03-disruptive.json /tmp/na03-down.json /tmp/na03-c23.json
     python3 -m tests.contract.report check /tmp/na03.json
     cp /tmp/na03.json tests/contract/reports/<newapi tag>_<proxy sha 前 12 碼>.json
     ```

     報告（PR 內文也貼摘要）有：每個 id 的狀態、new-api 版本、兩個 image 的宣告與 stg 實際 digest、總時間與 CT 等待、
     F10 的並發數／透支點數／上游錯誤率（交給 LLM-12b、NA-08）、C23 的 CT 桶回復秒數、F11 的 500 次數、U18
     （免費渠道 `param_override` 是否覆寫 client 的 `max_tokens`）。升到含 `45fbb149f` 的版本時加
     `NEWAPI_CONTRACT_EXPECT_PERGROUP=1`（F12 確認 Redis key 變成 `rateLimit:<uid>:free`），再改 `deploy/settings.json`
     的限流值與不變量（本檔〈PaaS 依賴的設定不變量〉與 `_comment_ratelimit`）。CI 每個 PR 另跑離線自檢
     （`selfcheck.py`）與 `gate_check.py`（改了 image 釘選卻沒有對應的綠色報告就紅）。
   - **負向對照（NA-03 驗收 2，換 new-api 版本或動到 `TRUSTED_PROXIES` 時做一次）**：`TRUSTED_PROXIES` 改成
     `none`（**不是空字串**：rc.44 空字串會退回預設、仍信任 10.0.0.0/8，`common/trusted_proxies.go`），X01／C24 必須失敗；
     改回後要綠。master 會 Recreate 兩次（各停 10–30 秒），放在 disruptive 視窗：

     ```bash
     kubectl -n new-api-stg set env deploy/newapi-master TRUSTED_PROXIES=none && kubectl -n new-api-stg rollout status deploy/newapi-master
     sleep 61   # AP 的 last_used_at 每 60 秒最多寫一次：等它可以被這次的請求改寫
     pytest tests/contract -k "x01 or c24"           # 預期 FAIL：AP 的 last_used_ip 變成代理 pod 的 10.42.x.x
     helm upgrade newapi ./chart -n new-api-stg -f deploy/woow-k3s-stg.yaml --wait   # 改回 chart 的 10.42.0.0/16
     pytest tests/contract -k "x01 or c24"           # 綠
     ```
   - `verify-settings deploy/settings.json deploy/settings-stg.json` exit 0（disruptive run 結束時套件已自動跑過一次；這裡再確認一次）。
   - `apply-channels --dry-run` exit 0。
5. prod 先手動備份：`kubectl -n new-api create job --from=cronjob/newapi-pg-backup pre-upgrade-$(date +%m%d)`
6. 送 Gitea PR，合併後 `helm upgrade ... --wait`；master 是 Recreate，會停約 10–30 秒
7. `helm test newapi -n new-api`，用一把測試 key 打 `/v1/chat/completions`，再跑 `verify-settings deploy/settings.json` 與 `apply-channels --dry-run`（exit 0），最後通知 PaaS。

只有最新版收安全修補，請至少每月升一次。

Apporo 那套（`deploy/apporo-k3s.yaml`）用的是 chart 的 new-api 映像。升版 PR 不必改 Apporo 的檔案：CI 的「Apporo checks」對它只會警告（例如 Apporo 的 proxy pin 落後時，這個組合沒有 stg 報告），不會讓 PR 變紅。Apporo 之後另開 PR 跟上，再自己 `helm upgrade`（[APPORO-K3S.md](APPORO-K3S.md)〈跟著 WOOW 改〉）。

## 資料保留、備份與還原（NA-07）

### 雙軌遷移：原每日備份保持運作

遵循 **stg 先、prod 後**：chart 的 `encryptedBackup.enabled`、`retention.enabled`
預設與 **stg／prod values 均為 false**，因此不預建新的加密備份 PVC、ConfigMap、
CronJob 或維護 NetworkPolicy；`monitoring.enabled` 也維持 false。
`enabled: true` 即使同時 `suspend: true` 仍會配置 PVC，**暫停不是容量保護**。
只有容量與公鑰前置通過後，才另行審閱 stg 的 enabled 變更；stg 驗收通過後再排 prod。

預設值保持既有 **`newapi-pg-backup` 名稱、`suspend: false`、03:45 Asia/Taipei、
`backup.keepDays: 7`（prod、stg 與 Apporo 都是；chart 預設仍是 14，prod 自 2026-10-25 起改成 7，見
[NA-07-RETENTION-ACTIVATION-20261025.md](NA-07-RETENTION-ACTIVATION-20261025.md)）**；使用原 PostgreSQL image、dump 驗證與原明文清理腳本。
它繼續掛 `newapi-backup` PVC，例行 Helm release 不會因缺少 age image／公鑰而停掉它。
原腳本以 `find -mtime +$KEEP_DAYS` 清除明文檔，沿用既有整日計數語意；新七日加密備份政策不套到這個舊軌。

stg 啟用資源後，新增 **`newapi-pg-backup-age`** 使用獨立 **`newapi-backup-age` PVC**，
`encryptedBackup.suspend: true`、`encryptedBackup.pruneEnabled: false`。
獨立 PVC 防止新 Job 爭用舊 RWO volume、清理舊明文或因新 PVC 掛載失敗影響舊 Job。
prod 的新 PVC 目標維持 20Gi、stg 5Gi；部署前必須同時核對 Longhorn 實體最低可用量、
配置排程餘額與兩份健康 replica，包含兩環境及新舊軌並行、成長和 rebuild 餘裕。
不可改小為10Gi就宣稱容量已過關，也不可調低最低可用量或提高 over-provisioning 繞過。
`retention.suspend: true`、`monitoring.enabled: false` 仍等候各自的 stg 驗收。

**遷移分三次審閱部署，禁止先停舊再試新：**

1. **先通過資源配置 gate，再加新軌，舊軌 active 不變。** 由核准的 image pipeline 用
   `images/backup/Dockerfile` 建置 PostgreSQL 16 + age + Bash，測試 uid 70、root FS 唯讀，
   提交 `encryptedBackup.image.repository/tag/digest` 與拉取 Secret 的名稱
   `encryptedBackup.imagePullSecrets`。私有 registry 憑證不進 values。
   負責人在離線可信裝置產生 identity，只把 `age-keygen -y <identity>` 的 **age1 公鑰**放
   `encryptedBackup.ageRecipient`；stg／prod 各用自己的公鑰，私鑰不進 image、repo 或叢集。
   `enabled: true` 時（包含 suspend=true）chart 要求 image pin、公鑰與以下
   `encryptedBackup.capacityVerification`。這是人工審閱證據的設定綁定，**不是 live lookup、
   scheduler simulation 或健康保證**；不得填假值。容量紀錄應包含最新 Longhorn 兩 replica
   排程、已存在的 Retain/PVC、新舊備份並行、兩環境配置、重建餘裕與實測加密 dump 大小。
   參考值不能由舊快照複製；依實際 release／namespace／storageClass／size 填寫：

   ```yaml
   encryptedBackup:
     capacityVerification:
       evidenceRef: "<最新已審閱容量紀錄的 URL 或 repo 路徑>"
       namespace: "new-api-stg"
       release: "newapi"
       storageClassName: "longhorn"
       requestedSize: "5Gi"  # prod 為20Gi，不能沿用stg紀錄
   ```

   公鑰的 Helm 格式檢查不取代 age checksum／可解密還原測試。沒有公鑰／容量紀錄時，
   保持 enabled=false；不建立 PVC、不調現有 Retain PV。這些檢查不授權部署。

2. **新舊並行並驗證新還原。** 設 `encryptedBackup.suspend: false`，保持
   `backup.enabled: true`、`backup.suspend: false`、`encryptedBackup.pruneEnabled: false`。
   chart 強制要求新軌有非佔位 digest、公鑰、image repository/tag；新 Job 失敗也不會停舊 Job。
   先觀察新 Job 定期成功，再從這個 namespace 實際產出的 `.dump.age` 依下方步驟完整解密、
   還原到臨時 DB、核對資料及告警。手動 Job 不證明六小時排程正常，需一起觀察排程證據。
3. **審閱證據後才停舊／開新檔清理。** 將下列 `encryptedBackup.restoreVerification`
   記錄提交至該環境 values；`evidenceRef` 需連到可審核的 Job、排程、還原結果與告警紀錄。
   記錄必須使用相同 image digest、公鑰、namespace、release，archive SHA-256 不可全零：

   ```yaml
   encryptedBackup:
     restoreVerification:
       evidenceRef: "<可審核的還原驗收紀錄 URL 或 repo 路徑>"
       archiveSha256: "sha256:<實際已還原加密檔的 64 位 SHA-256>"
       imageDigest: "sha256:<該備份 Job 的真實 image digest>"
       recipient: "<該加密檔的 age1 公鑰>"
       namespace: "new-api-stg"  # prod 必須是 new-api，不能借 stg 證據
       release: "newapi"
       verifiedAt: "2026-10-21T12:00:00Z"  # 實際成功還原時間
   ```

   **先有上述已驗證 evidence 的獨立部署，再以後續部署**將 `backup.suspend: true`
   （保留原 CronJob 名稱，方便回退）、`encryptedBackup.pruneEnabled: true`。
   `backup.enabled: false` 同樣受 gate 保護，初次切換優先 suspend 而非刪除舊 Job。
   guard 拒絕新軌 disabled／suspended、證據缺漏或對不上公鑰／digest／環境的停舊與清理操作。
   Helm 只驗證**操作人員的審閱聲明與設定相符**，不連 live DB、不驗證紀錄真假或時效，
   不能用任意填值替代真實還原。更換 image／公鑰後，需重新驗證；沒有新證據時先恢復
   `backup.suspend: false`、`encryptedBackup.pruneEnabled: false` 再修改新軌。

新軌預設保留所有舊加密檔直到啟用清理，所以必須在七天窗口內完成驗收並留意容量。
新腳本**永不刪舊軌明文檔**；停舊後原 PVC 保留，經負責人確認可回復與保留需求後，
再另行人工處理舊明文／PVC。私鑰輪替時舊私鑰保存到所有對應備份到期，並保有離線副本。

回退：先把 `backup.enabled: true`、`backup.suspend: false` 部署回原每日工作，
確認其成功後才在後續部署停新軌、關閉新軌清理。不能在舊軌仍停用時停掉新軌；guard 會拒絕。
本次 dormant 補強未操作 live 環境；#18 的 age image pin 保留，owner 公鑰、
容量配置紀錄與真實還原證據仍待提供。合併不代表 NA-07 live AC 已通過。

### 容量阻擋與告警驗收狀態（2026-10-21補強）

沿用主線04:20 UTC唯讀容量評估：Longhorn v1.10.2，2 replicas、205%配置上限、25%最低可用；
31zix／z0v3w 因 Longhorn DiskPressure 不合格，另兩磁碟的排程餘額約15.90／14.28GiB。
目前20Gi新replica無合格磁碟；即使stg5Gi加prod10Gi，所需15Gi也超過14.28Gi。
這是歷史前置阻擋，本補強沒有重查叢集；部署前重新核對，PVC Bound不代表兩份healthy。

容量／失敗／stale告警沿用本chart的PrometheusRule路徑；不是LLM-14已接入的聲明。
啟用前確認CRD、ruleSelector、kube-state-metrics、kubelet volume stats及Alertmanager收件人；
只看到規則存在不算告警送達。依票以1%門檻驗證Job非0與實際通知，現未執行。
七日每六小時至少28份完整加密dump，還須當次.part與成長餘裕；prune關閉期間不會停在七日，
須在容量可接受的驗收窗口完成還原。資料庫大小不等於PVC用量，兩者需分開監測。

### 保留 180 天

- `newapi-retention` 每天 **04:30 Asia/Taipei**，保留 `retention.days: 180` 天；chart 拒絕改成其他天數，避免未審閱的資料刪除政策。
  rc.53 的 [model/log.go](https://github.com/QuantumNous/new-api/blob/v1.0.0-rc.53/model/log.go)
  與 [model/audit_log.go](https://github.com/QuantumNous/new-api/blob/v1.0.0-rc.53/model/audit_log.go)
  皆為 `CreatedAt int64`／PostgreSQL `bigint`，內容是 Unix 秒數，不能用 timestamp 直接比較（rc.44 相同；rc.53 的 audit_log 只多一個索引）。
  來源 URL、檔案 SHA-256 與欄位宣告記於 `tests/maintenance/fixtures/rc53-schema.json`（前一版 `rc44-schema.json` 保留作紀錄）；升版需重新核對。
  工作啟動時先確認兩張表的時間欄位都是 bigint，才開始刪除。
- 同一次執行固定 cutoff，僅刪 `created_at < floor(epoch(now())) - days*86400`。
  每批最多 **10,000** 列、每批獨立交易、批間 sleep 1 秒；`FOR UPDATE SKIP LOCKED` 跳過
  其他請求持有的列鎖，lock timeout 2 秒、statement timeout 30 秒。跳過且仍鎖定的舊資料會留待
  下次執行，不宣稱單次 job 一定刪完所有被鎖的列。每表最多 1,000 批；達上限或 SQL 失敗會非 0，
  讓監控看到。CronJob 禁止重疊，Job 最長兩小時。
- NetworkPolicy 只放同 release 的 `retention` component 到 PostgreSQL 5432（另有共用 DNS），
  不放行 API、Valkey 或公網。使用既有 PostgreSQL Secret，service account token 不掛載。
- **PaaS 用量頁只顯示 180 天內資料**。因為日批次，DB 實際可能短暫留有超過 180 天的列，
  UI／API 查詢仍須自己帶 180 天範圍；此票只改 chart/doc，不修改 PaaS。`DELETE` 不會立刻縮小
  PVC，autovacuum 主要回收表內可重用空間；不要為了縮檔在服務中執行 `VACUUM FULL`。

stg 啟用前，用實際查詢計畫確認兩張表的時間索引（下例 `logs`，再以 `audit_logs` 重跑）。
只用 `EXPLAIN`，**不要在共享 stg 加 `ANALYZE` 執行刪除**：

```sql
EXPLAIN (COSTS, VERBOSE)
WITH picked AS (
  SELECT id FROM logs
  WHERE created_at < floor(extract(epoch FROM now()))::bigint - 180::bigint * 86400
  ORDER BY created_at, id LIMIT 10000 FOR UPDATE SKIP LOCKED
), deleted AS (
  DELETE FROM logs WHERE id IN (SELECT id FROM picked) RETURNING 1
)
SELECT count(*) FROM deleted;
```

假資料／正式批次 SQL 的執行要在批准的 stg 測試窗口，記錄兩表舊／新列數、Job 耗時、
鎖等待與同時 `/v1/chat/completions` 的可用性；若查詢走大表掃描或排序過重，先調查索引／統計，
不要直接解除暫停。

### 每六小時 age 加密備份、保留七天

- `newapi-pg-backup-age`：`45 */6 * * *`，台北 **00:45／06:45／12:45／18:45**。
  RPO 目標六小時，只有定期成功且可還原時才成立。`Forbid`、排程容許延遲 30 分鐘、Job 最長一小時，
  失敗最多重試兩次，不讓掛起的 Job 永遠壓住後續排程。
- Bash `set -euo pipefail` 執行 `pg_dump -Fc | age -r "$AGE_RECIPIENT" -o <檔名>.part`，
  兩端都成功才原子改名 `/backups/newapi-age-<UTC 時間>-<pid>.dump.age`。
  age 加密驗證失敗或 pg_dump 中途失敗不發布正式檔、不刪既有完整備份；不寫明文暫存 dump。
  接收公鑰無效時失敗，沒有不加密的 fallback。
- 預設 `PRUNE_ENABLED=false`，即使成功也不刪任何既有完整檔或舊 `.part`。
  還原證據經審閱且 `encryptedBackup.pruneEnabled: true` 後，成功才清理 **>= 七天**的
  `newapi-age-*.dump.age`（分鐘精度）與超過兩小時的 `newapi-age-*.dump.age.part`。
  腳本不匹配舊 `newapi-*.dump` 或舊格式加密檔，失敗只移除當次 `.part`。
- Job 輸出 `pg_database_size_bytes`、`backup_pvc_used_percent`；備份檔本身仍屬機密。
  加密只保護 dump，不能取代 Secret／PVC RBAC、Longhorn 容量管理或異地備份。

### 容量與告警管道：既有 Prometheus／Alertmanager

選用叢集既有監控，不另外寫入 PaaS LLM-14。本票以可選的 `PrometheusRule` 提供：

| 訊號 | 行為 |
|---|---|
| 備份 PVC `df -Pk` 使用率 **>70%** | 完整加密檔保留，Job 非 0；閾值為 `encryptedBackup.capacityWarningPercent` |
| PostgreSQL 與備份 PVC 真實使用率 **>70% 持續 5m** | `NewapiPVCAboveCapacityThreshold`；閾值 `monitoring.capacityWarningPercent` |
| backup／retention Job failed **持續 1m** | `NewapiMaintenanceJobFailed`（含 image pull、SQL、加密、容量失敗） |
| 舊 active 軌 25 小時沒有成功（含從未成功）**持續 5m** | `NewapiLegacyBackupStale`，配合每日節奏 |
| 新 active 軌七小時沒有成功（含從未成功）**持續 5m** | `NewapiEncryptedBackupStale`，配合六小時節奏；預設暫停時不產生此規則 |

PostgreSQL 指標用 `kubelet_volume_stats_used_bytes/capacity_bytes`，含 WAL／其他檔案，
**不能把 `pg_database_size` 除以 PVC 宣告容量當成真實磁碟使用率**。PVC 選擇僅限 release 的
`newapi-backup`、`newapi-backup-age` 與 `data-newapi-postgres-<ordinal>`（stg 的 5Gi、prod 20Gi 皆適用）。
告警需 kubelet volume stats、kube-state-metrics 的 Job failed、CronJob created／last successful
指標；若目前版本未開 last successful 指標，先調整該 collector。Prometheus 需選到此 namespace
及 rule labels，Alertmanager 需路由給負責人。Job 失敗歷史保留三份，所以告警可能到舊失敗 Job
移除才解除；先保留排錯證據再清理。這些接線與實際通知尚待 stg 驗收。

驗收時在 stg 把 encryptedBackup 與 monitoring 的兩個門檻暫設 **1%**，手動觸發新加密備份 Job，確認非 0、加密完整檔仍在、
規則觸發且負責人收到通知；再恢復 70%。手動 Job 名稱需沿用 release/CronJob 前綴加數字，
例如 `newapi-pg-backup-age-<unix 秒>`；失敗規則依 namespace＋此前綴比對，不依賴手動 Job
可能沒有的 CronJob owner reference。正式排程產生的 Job 同樣符合此命名。
監控停用／無 metrics 時不能宣稱容量告警已上線。

### 先離線解密，再還原到臨時 DB

1. 在已批准的 stg 窗口，用暫時 helper pod **唯讀**掛新 `newapi-backup-age` PVC，uid／gid 70、無 service-account
   token、符合 release 的 backup-encrypted label。RWO 的 PVC 需排到同節點或等 Job 結束後掛載。
   只帶走 `.dump.age`，例如已有 `na07-export` helper 時：

   ```bash
   umask 077
   kubectl -n new-api-stg exec na07-export -- cat /backups/<完整檔名>.dump.age > ./newapi-stg.dump.age
   ```

   複製完刪 helper；私鑰始終在負責人的可信裝置，**不複製到 helper／postgres pod／Kubernetes Secret**。
2. 在可信、加密磁碟的本機解密；先確認 age 完整驗證成功，才使用明文檔（不要直接把未驗證完畢的
   解密串流送到會修改現有 DB 的 pg_restore）。使用匹配 PostgreSQL 16 或更新且相容的工具：

   ```bash
   set -euo pipefail
   umask 077
   restore_tmp=$(mktemp -d)
   trap 'rm -rf "$restore_tmp"' EXIT
   age -d -i /離線可信位置/owner-identity -o "$restore_tmp/newapi.dump" ./newapi-stg.dump.age
   pg_restore --list "$restore_tmp/newapi.dump" > /dev/null
   # 事先在隔離的臨時 PostgreSQL 建好空 DB；libpq service 指向該 DB，帳密在本機 0600 設定。
   # newapi-dr-test 必須是臨時 DB，不能是 newapi 現用 DB。
   pg_restore --exit-on-error --no-owner --no-privileges \
     --dbname='service=newapi-dr-test' "$restore_tmp/newapi.dump"
   # 在臨時 DB 核對 users/tokens/channels/logs/audit_logs 列數與取樣，再刪除測試 DB。
   ```

   錯誤私鑰或損毀檔必須使解密失敗；`grep` 找不到 `sk-` 只能當輔助檢查，不能取代 age 解密驗證。
   清除本機明文暫存、停用 trap 並退出測試 shell；加密磁碟／tmpfs 才能避免 SSD 上刪檔無法安全抹除的問題。
3. 真正覆寫服務 DB 是 NA-09 災難復原窗口：先取得新備份、停下 **master、全部 slave、會寫入的
   proxy／PaaS 工作與 retention**，在隔離 DB 驗證成功後才由負責人切換或批准覆寫。
   `--clean` 具破壞性，這裡不提供對 live namespace 的直接覆寫指令。同步保全原
   `SESSION_SECRET`／`CRYPTO_SECRET` 等 Secret；`pg_dump` 不含 Kubernetes Secret。

### 本機驗證與剩餘現場驗收

離線檢查（不讀 kubeconfig／不連 live）：

```bash
helm lint ./chart
helm template newapi ./chart -n new-api-stg -f deploy/woow-k3s-stg.yaml > /tmp/newapi-render.yaml
scripts/chart-guards.sh
python3 -m unittest discover -s tests/maintenance -v
python3 -m unittest discover -s scripts/tests -v
python3 tests/contract/selfcheck.py
```

選用真工具的整合測試（工具需已安裝；私鑰／DB 僅在自動清理的臨時目錄，PostgreSQL 只開 Unix socket）：

```bash
NA07_POSTGRES_BIN=/path/to/postgres16/bin \
NA07_POSTGRES_CLIENT_BIN=/path/to/postgres16-client/bin \
NA07_AGE_BIN=/path/to/age \
python3 -m unittest discover -s tests/maintenance -v
```

未提供工具時會明示 skip，不能把 skip 視為真還原成功。本機測試涵蓋兩張表各 10,001 筆舊列、
近期列、嚴格邊界、被鎖列、schema 不符、批次上限、dump／age 失敗、未驗證前不清理、驗證後僅清新檔、舊軌 default active／停舊 gate、七日清理、1% 容量失敗、
真 age 錯誤私鑰與真 pg_dump→age→離線解密→臨時 DB pg_restore。

待 stg：建置 image 的 non-root／唯讀 FS／busybox 工具行為；兩表 EXPLAIN 與索引；04:30／每六小時
排程與七日過期清理；測試私鑰還原；1% 閾值 Job 失敗＋Alertmanager 實際通知；舊／新列數、
Job 耗時及鎖等待；retention 期間 `/v1/chat/completions` 正常；新舊軌並行、還原證據與後續停舊 gate；正式站部署由負責人後續處理。


## 網路

- 進：只有 cloudflared、同 ns 的 `newapi-proxy`（`proxy.enabled` 時）與 helm test pod 能連 `newapi:3000`；`networkPolicy.clients` 能再加叢集內客戶端，但限制見下一點。
- 出：DB、Valkey、`networkPolicy.upstreams`（目前 LiteLLM svc203）、公網 80/443；私網（10/8、172.16/12、192.168/16、100.64/10、169.254/16）一律擋，防管理員把渠道 base URL 指到內網。
- `TRUSTED_PROXIES=10.42.0.0/16`（`newapi.trustedProxies`）：new-api 相信 pod 網段送來的 `X-Forwarded-For`，限流與稽核都拿它當來源 IP。這樣做安全的前提是 NetworkPolicy 只讓這三種 pod 連到 `newapi:3000`（DESIGN §1.4.1）：
  - cloudflared：把真實的 client IP 放進 XFF；
  - 同 ns 的 `newapi-proxy`：刪掉進來的 XFF，一律覆寫成單一合成 IP（198.18.0.0/15：`.0.1` AP、`.0.2` anon、`.0.3` OP、`.0.4` break-glass、`.0.5` 代理自己的 readiness，其餘是 PaaS 租戶；合成 IP 對照表在 PaaS），所以 new-api 記到 PaaS 來的 IP 都是合成 IP，限流也按租戶計；
  - helm test pod：只打 `/api/status`。

  **`networkPolicy.clients` 加進來的客戶端同樣被信任 XFF**，可以任意冒用別人的限流桶與稽核 IP：只能加會自己覆寫 XFF 的代理。PaaS 一律走 `newapi-proxy`，Odoo 與租戶 pod 都不能加進 `clients`。
- Valkey：只收 new-api（預設使用者，`requirepass`）與 `newapi-proxy`（`proxy.enabled` 時；ACL 使用者 `newapi-proxy`，只能 `SET` `newapi-proxy:replay:*` 與 `PING`，讀不到 new-api 的 session、快取與限流計數）。
- 手動 apply、不在 Helm 裡的物件（`deploy/litellm-from-newapi-ingress.yaml`、`deploy/litellm-from-newapi-stg-ingress.yaml`）：`scripts/check-drift.sh --context woow-k3s` 比對叢集與 git（`kubectl diff`，唯讀）。**PaaS canary 失敗或 type=5 錯誤率升高時，第一步先跑它**（DESIGN §7.4）；漂移就照輸出的指令重新 apply。Apporo 那套的兩個手動物件不歸它管，用 Apporo 自己的 `scripts/apporo_check_drift.sh` 比對（[APPORO-K3S.md](APPORO-K3S.md)〈手動套用的物件〉）。
- 經 Cloudflare 的請求 100 秒內沒回標頭會 524；長的非串流請求請用串流。

## 已知限制

- 沒有 `/metrics`；`/api/status` 不檢查 DB。
- `/v1/messages/count_tokens` 回 404。
- 每個模型都要先設價格（倍率），否則請求被拒。
- 兌換碼、儲值、邀請返利要先在後台確認「金流合規條款」才能開。
- **渠道被自動停用後不會自己恢復。** rc.44 遇到上游回 401、錯誤訊息含 7 句內建停用關鍵字之一等情況會停用渠道（`AutomaticDisableChannelEnabled`；正式站、stg、Apporo 都沒有改停用條件），只有定時渠道測試和後台的〔測試所有渠道〕會把它打開：被自動停用、這次測試成功，而且 `AutomaticEnableChannelEnabled` 開著（`controller/channel-test.go` 的 `testChannelForHealthCheck`、`service/channel.go` 的 `ShouldEnableChannel`）。後台單一渠道的〔測試〕（`TestChannel`）只回報結果，**不會**把它打開。定時測試要 `monitor_setting.auto_test_channel_enabled`，或 master 的 `CHANNEL_TEST_FREQUENCY`／`CHANNEL_TEST_ENABLED`，正式站、stg、Apporo 都沒有（2026-11-18 唯讀核對）。所以修好原因之後，最直接的做法是在後台把那個渠道的狀態改回啟用。〔測試所有渠道〕也會把它打開，但它會對每個沒有被手動停用的渠道各打一次上游；還在啟用的渠道這次測試失敗（含回應超過 `ChannelDisableThreshold`，預設 5 秒）時，反而會被停用。停用時 rc.44 會通知 root（`NotifyRootUser`，預設是寄信），但三套都沒設 SMTP，信寄不出去：渠道停了要靠用量或客戶回報才會發現。

## 渠道、分組與價格（2026-10-16 實測配置）

| 渠道 | 類型 | 分組 | 模型 |
|---|---|---|---|
| LiteLLM svc203 · API（可販售） | vLLM（62） | `default` | 40 個 OpenRouter 模型＋2 個自架 Qwen3-4B |
| LiteLLM svc203 · ChatGPT 訂閱（內部測試） | vLLM（62） | `internal` | 22 個 `chatgpt/`、`toypark1234/`、`apporo/` 模型 |

- 目標配置（DESIGN §7.2）在 `deploy/pricing/channels.json`：付費渠道只放 plan 的 27 個 API 模型。原本放兩個 Qwen 的「LiteLLM svc203 · 免費試用（自架 Qwen）」已隨免費試用移除（PROD-ALIGN D：正式站 2026-12-26 P7 刪 free 分組、2026-12-27 P8 刪 Qwen 倍率、P9 刪已停用的渠道），兩個 Qwen 也不在 plan 裡（`apply-pricing` 不動 plan 以外的模型，所以不會寫回）。LiteLLM 成本 0 的 13 個模型（OpenRouter `:free`、`openrouter/free` 等）不賣，列在 plan 的 `unpriced`：倍率 0 在 rc.44 對任何分組都是免費、不計費（NA-02 審查；負責人 2026-10-17 決定不賣，D20；日後要賣就先在 plan 給非 0 價格再移回 `api`）。stg 的付費渠道在 NA-01 時還有這 13 個，2026-10-17 已依 D20 移除（40 → 27；之後 `apply-channels --dry-run` 兩個渠道都 ok、`paid-models-priced` 通過）；正式站在 NA-04 以 `apply-channels --update` 套用後更新本表。
- 兩個渠道共用 LiteLLM 金鑰 `newapi-litellm`（US$5 預算）；base URL 走叢集內 `svc-a8389061-litellm.paas-ws-32e92be2.svc.cluster.local:4000`。
- vLLM 渠道固定 6 條 `converter: none` 路由：Chat／Messages／Responses 原樣轉給 LiteLLM。
- `internal` 不在 `UserUsableGroups`：只有自身分組是 `internal` 的帳號用得到，一般帳號建 token 也選不到。
- 模型倍率（倍率 1＝US$2／百萬 token）：plan `api` 的長名稱＝LiteLLM 成本；member-six 的 4 個短名（plan `member`：opus 2.48／5／0.05、sonnet 1.24／5／0.05、deepseek-pro 0.8184／3／1、deepseek-flash 0.186／4／1，依序是 ModelRatio／CompletionRatio／CacheRatio）＝成本 ×1.24，和 stg 相同。`GroupRatio.default` 是 1，不另外加價（2026-12 以前是 1.3，正式站早已是 1）。短名由另一個 type 1 渠道提供（`channels.json` 的 `_comment_member`，PROD-ALIGN B3 建立，不歸 `apply-channels` 管）。
- 固定倍率不會跟著 OpenRouter 浮動價走（實測 DeepSeek V4.1 Flash 少收 56%）；要定期重算或把加價抓寬。
- 帳號只由管理員建立；加額度用 `POST /api/user/manage {"action":"add_quota","mode":"add"}`（有稽核紀錄）。

## staging（new-api-stg，2026-10-17 起）

給 PaaS「AI 模型」分頁在 stg 實測用。與正式站同版、同 chart、同一份 `deploy/settings.json`，再疊 `deploy/settings-stg.json`。

```bash
kubectl create ns new-api-stg && kubectl label ns new-api-stg app.kubernetes.io/part-of=woow-k3s-newapi
helm upgrade --install newapi ./chart -n new-api-stg -f deploy/woow-k3s-stg.yaml --wait
kubectl apply -f deploy/litellm-from-newapi-stg-ingress.yaml
kubectl -n new-api-stg port-forward svc/newapi 3301:3000 &
NEWAPI_ROOT_USER=<root 名稱> scripts/bootstrap-root.sh http://127.0.0.1:3301 ~/.config/newapi-stg/root-credentials
A="scripts/newapi_admin.py --base http://127.0.0.1:3301 --creds ~/.config/newapi-stg/root-credentials --target stg"
$A apply-settings deploy/settings.json deploy/settings-stg.json
$A apply-pricing
# LiteLLM 金鑰在 LiteLLM pod 內產生後直接 pipe 進來（不落地）：
#   ... | $A apply-channels --key-alias newapi-stg-litellm --key-file -
scripts/bootstrap_service_account.py --base http://127.0.0.1:3301 --root-creds ~/.config/newapi-stg/root-credentials \
  --svc-user wpsvc-stg --svc-creds ~/.config/newapi-stg/service-account \
  --namespace new-api-stg --secret newapi-proxy-pats --label stg
```

**唯讀檢查用另一把短期 PAT**，和正式站一樣：瀏覽器經 port-forward（`http://127.0.0.1:3301`）以 root 登入 → 個人設定 → 存取權杖，建 `ops-stg-<日期>`、1 天到期，只勾 `option:read`（要做渠道漂移檢查再加 `channel:read`），存成 0600 檔（〈用 PAT 操作〉第 2 步），用完撤掉並刪檔：

```bash
B="scripts/newapi_admin.py --base http://127.0.0.1:3301 --token-file ~/.config/newapi-stg/pat-ops"
$B verify-settings deploy/settings.json deploy/settings-stg.json
$B apply-channels --dry-run
```

**不要借代理的 OP**（Secret `newapi-proxy-pats` 的 `op`）：它是 PaaS 的 180 天憑證，拷到維運機器上就多一處外洩點；經 port-forward 用它，new-api 會把它的 `last_used_ip` 改成 127.0.0.1（最多每 60 秒寫一次），稽核也分不出是維運還是代理在讀。這會讓 NA-03 的 X01／〔PROV〕C24（`last_used_ip` 要是代理的合成 IP 198.18.0.3）失敗，所以契約測試期間絕對不行；平常萬一用了，下一次代理呼叫就會把它改回合成 IP。

- 沒有公開網址（cloudflared 關閉）；呼叫一律走叢集內或 port-forward。
- 上游：LiteLLM 金鑰 `newapi-stg-litellm`（US$1 預算，40 個付費模型＋2 個 Qwen）。
- 服務帳號 `wpsvc-stg`（role 10，channel 權限關閉）；PAT 在 Secret `new-api-stg/newapi-proxy-pats`（key `ap`、`op`，180 天到期，到期日在 annotation）。
- stg 的 root 不開 2FA，好讓 `bootstrap_service_account.py` 用密碼取得 step-up proof；正式站的 root 有 2FA，這幾步要在瀏覽器做。
- **Secret 一律用 create／replace 寫入，不要 `kubectl apply`**：apply 會把整個物件（含 token）複製進 `last-applied-configuration` 註解。
- 經 port-forward 時 new-api 看到的來源 IP 都是 127.0.0.1，登入、verify、建 PAT 共用同一個 20 次／20 分的桶；`newapi_admin.py --creds` 每跑一次就登入一次（並在結束時撤掉 session，但 24 小時 100 個的發出上限照算），常跑的檢查用 PAT。

## 搬進 Odoo namespace（nsmove，2026-12 起）

本人 12-22 定案：兩套 New API 整個 Helm release 搬進 Odoo 所在的 ns（stg：new-api-stg → paas-stg-system；prod：new-api → paas-system）。設計、runbook 和審查在 woow-llm-gcp-vertex `phase3/newapi-ns-move/`（DESIGN v2.3、RUNBOOK-1）。本 repo 只提供下面這些檔，**實際操作照 runbook，不要直接拿這裡的命令執行**：

- `deploy/woow-k3s-stg-paas.yaml`、`deploy/woow-k3s-paas.yaml`：新 ns 用的 values。和舊檔的差別只有 `proxy.ingress.sameNamespace: true`、沒有 `proxy.clients`（D1：同 ns 所有 Pod，只開 8080／8081）；stg 另外 `encryptedBackup.enabled: false`（DESIGN Q15）。
- `deploy/nsmove-dark.yaml`（cloudflared 關、retention 暫停）、`deploy/nsmove-quiesce.yaml`（再加 `proxy.enabled=false`）：疊在 values 後面用。**兩份都不准加 `backup`**（維運守衛會擋；pg-backup CronJob 一律在 install／upgrade 後用 `kubectl patch` 暫停）。對既有 release 做 quiesce upgrade 會刪掉 `newapi-secrets` 的 `PROXY_VALKEY_PASSWORD`，再打開 proxy 前要照 runbook 同步回原值。
- `deploy/nsmove/shims-{stg,prod}.yaml`：舊 ns 的 ExternalName（`newapi-proxy`、`newapi`），uninstall 舊 release 後立刻建。
- `deploy/litellm-from-newapi-paas{-stg,}-ingress.yaml`：svc203 ns 的新增 ingress NP（要本人授權）；建好後 `scripts/check-drift.sh --nsmove-stg`（或 `--nsmove-prod`）一起檢查。舊的 `-ingress` 保留到回退保留期結束。
- `deploy/nsmove/svc203-stg-from-newapi.yaml`：stg 專用 LiteLLM 那一側的 ingress，等 stg New API 改打 svc203-stg 時才用（不屬於第①件）。
- `deploy/woow-k3s-stg.yaml` 搬完後只供回退重裝，**不要再對 new-api-stg 跑 helm upgrade**。
- CI `scripts/nsmove_render_check.py`：組合 render、overlay 不含 backup、D1 形狀；改到 nsmove 檔時另外證明現有 render 逐位元不變。

## newapi-proxy（PaaS → new-api 的唯一通道）

程式碼與線上契約在 PaaS repo（`woow_paas_platform` 的 `extra/newapi-proxy/README.md`）；本 chart 只負責部署（`chart/templates/proxy.yaml`，`proxy.*` values）。prod 已打開（NA-05，2026-10-25，`deploy/woow-k3s.yaml`）；stg 在 `deploy/woow-k3s-stg.yaml` 打開；Apporo（`deploy/apporo-k3s.yaml`）先休眠，2026-11-18 由它自己的啟用 PR（#47）打開。

| 物件 | 說明 |
|---|---|
| Deployment `newapi-proxy` | 2 replica、`maxUnavailable: 0`；8080 簽章代理、8081 管理埠；readiness＝`:8081/readyz`（new-api 的 `/api/status` 與 Valkey 都通才 Ready）、liveness＝`:8081/healthz`；`terminationGracePeriodSeconds: 60`（preStop 5＋代理的關機等待 40）；uid 65532、root FS 唯讀 |
| PodDisruptionBudget `newapi-proxy` | `minAvailable: 1` |
| Service `newapi-proxy` | `8080`（Odoo 端 `newapi_proxy_url`，stg：`http://newapi-proxy.new-api-stg.svc.cluster.local:8080`）、`8081`（`/readyz`、`/healthz`、`/metrics`；PaaS 健康檢查讀 `:8081/readyz`） |
| NetworkPolicy `newapi-proxy` | 進：`proxy.clients` 每一項都是「非空的 namespaceSelector **且** 非空、指定 `app.kubernetes.io/component` 的 podSelector」（chart 會擋太寬的），外加 helm test pod，8080 與 8081；出：new-api 3000、Valkey 6379＋鏡射 ingress 來源（只到 32768–60999 這段 ephemeral port；k3s 內建 enforcer 會把部分回包當成新的 egress），DNS 走 release 共用的 allow-dns |
| ConfigMap `newapi-proxy` | 前綴 regex、租戶 IP 範圍、加額度每小時總量、in-flight 上限、連線上限、免費模型、AP／OP 到期日、break-glass、Valkey 位址 |
| Valkey ACL 使用者 `newapi-proxy` | 跨 replica 的重放紀錄；密碼由 chart 產生在 `newapi-secrets` 的 `PROXY_VALKEY_PASSWORD`。**打開或關掉 proxy 會改 Valkey 的啟動參數，Valkey 重啟一次**（Recreate；只是快取，DB 才是權威：使用者要重新登入 new-api 後台、限流計數歸零）。確認：`kubectl -n <ns> exec deploy/newapi-valkey -- valkey-cli ACL USERS` 列得出 `newapi-proxy` |

### Secret（值不進 repo、不進任何檔案或 log）

一律從 stdin 或 0600 暫存檔 `kubectl create`／`replace`，**不要 `kubectl apply`**（會把值複製進 `last-applied-configuration` 註解）。在終端機手動讀 Secret 時也**不要讓 kubectl 格式化**：不用 `-o yaml`、`-o jsonpath`、`-o go-template`。template 一出錯，kubectl 會把整個 Secret（含所有值）印到 stderr，後面接 pipe 也擋不住（2026-11-17 事故）。一律 `-o json 2>/dev/null` 交給 python 取一個 key，並檢查格式（〈簽章金鑰的函式〉的 `cur()`）；值只進變數或 0600 暫存檔。repo 裡的工具（`scripts/apporo_sync.py` 的 `read_secret`／`read_annotation`、`scripts/bootstrap_service_account.py` 的 `secret_annotation`）雖然用 `-o jsonpath`，但 kubectl 的 stdout 與 stderr 都收進程式裡，錯誤訊息不帶 kubectl 的輸出，不會印到終端機。**代理不會察覺 Secret 改了**：env 只在 pod 啟動時讀，改完一定要 `kubectl -n <ns> rollout restart deploy/newapi-proxy`。

| Secret | key | 內容 |
|---|---|---|
| `newapi-proxy-pats` | `ap`、`op` | 服務帳號 AP 與 root 的 `option:read` OP（stg 由 `scripts/bootstrap_service_account.py` 寫入，到期日與 token hint 在 annotation） |
| `newapi-proxy-hmac` | `web`、`cron` | 代理端簽章金鑰，各自是 `kid:secret[,kid:secret]`（代理接受清單內任一把；kid `[A-Za-z0-9_-]{1,64}`、secret `[A-Za-z0-9_-]{32,256}`；兩組的 kid 與 secret 都不能重複） |
| Odoo 端複本 | stg `web`、`cron`；prod `proxy-auth-web`、`proxy-auth-cron` | 同樣的金鑰，**Odoo 用清單的第一把簽**：stg `paas-stg-system/paas-stg-newapi-proxy-client`，prod `paas-system/paas-odoo-platform-llm`（`kubectl create` 建的）。簽章金鑰：網頁 pod 只讀 `proxy-auth-web`，排程 pod 只讀 `proxy-auth-cron`。prod 這個 Secret 還放著 Odoo 的 Fernet 金鑰 `fernet-keys`，兩個 pod 都讀，而且不是 optional：**不可**用只含簽章金鑰的 `create … \| replace` 重建它，`fernet-keys` 會被刪掉，兩個 Odoo pod 下次啟動就起不來，Fernet 金鑰沒有離線備份就救不回來。輪替用〈輪替：簽章金鑰〉的「正式站與 Apporo」做法。（2026-11-17 唯讀核對） |
| `newapi-proxy-registry` | `.dockerconfigjson` | 拉 `jcr-prod.woowtech.io/woow-paas-docker-local/newapi-proxy` 的唯讀憑證（`proxy.imagePullSecrets`） |
| `newapi-secrets` | `PROXY_VALKEY_PASSWORD` | chart 產生、永久保留（同一個 Secret 的其他 key 見〈機密資料放哪裡〉） |

**第一次建立簽章金鑰**（兩端同一組值；值只短暫落在 0600 暫存檔，建完立刻刪除）：

```bash
k() { printf '%s:%s' "$1" "$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"; }
umask 077; f=$(mktemp)
{ printf 'web='; k web-$(date +%Y%m%d); printf '\ncron='; k cron-$(date +%Y%m%d); printf '\n'; } > "$f"
kubectl -n new-api-stg create secret generic newapi-proxy-hmac --from-env-file="$f"
kubectl -n paas-stg-system create secret generic paas-stg-newapi-proxy-client --from-env-file="$f"   # Odoo 端複本
shred -u "$f" 2>/dev/null || rm -f "$f"
kubectl -n new-api-stg rollout restart deploy/newapi-proxy && kubectl -n new-api-stg rollout status deploy/newapi-proxy
```

**拉 image 的憑證**（JCR 唯讀帳號；密碼從鍵盤讀、不進 history 與 argv）：

```bash
umask 077; f=$(mktemp)
read -rp 'JCR 唯讀帳號: ' u; read -rsp 'JCR 唯讀密碼: ' pw; echo
printf '{"auths":{"jcr-prod.woowtech.io":{"auth":"%s"}}}' "$(printf '%s:%s' "$u" "$pw" | base64 -w0)" > "$f"; unset pw
kubectl -n new-api-stg create secret generic newapi-proxy-registry --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$f"
shred -u "$f" 2>/dev/null || rm -f "$f"
```

stg 與 prod 的簽章金鑰、AP、OP、Valkey 密碼必須全部不同（NA-05 驗收）。

### 升版

- 新 image：PaaS repo 的 `build-newapi-proxy` workflow（develop／main 自動，或在分支手動 dispatch）只推 `newapi-proxy:<commit sha>`，job log 最後印出 digest；把 `proxy.image.tag`（sha）與 `proxy.image.digest` **commit 進** `deploy/woow-k3s*.yaml`，走本 repo 的 PR，再 `helm upgrade -f deploy/woow-k3s*.yaml`。不要用 `--set` 補 digest：git 和叢集會對不上，下一個照檔案跑 `helm upgrade` 的人會滾回拉不到的 image（`maxUnavailable: 0`，rollout 卡住）、AP／OP 到期日也會被清空。
- **代理改版的 gate（合併 prod PR 之前）**：
  1. 先只改 `deploy/woow-k3s-stg.yaml` 的 sha／digest，`helm upgrade newapi ./chart -n new-api-stg -f deploy/woow-k3s-stg.yaml --wait`；
  2. 在 stg 跑〈升版〉第 4 步的 (1)–(4) 全套（X01–X09、C24 都在主 run 與 disruptive 視窗裡；gate 要每個 id 都綠，
     所以 C23 的 429 與 X06 的上游關閉也要跑），合併後 `python3 -m tests.contract.report check` 要 `gate: open`；
  3. 把合併報告 commit 成 `tests/contract/reports/<newapi tag>_<新 sha 前 12 碼>.json`，和 stg 的 pin 同一個 PR（CI 的 contract gate 會核對 digest）；
  4. 之後才送改 `deploy/woow-k3s.yaml`（prod）的 PR，CI 一樣要找到同一個 sha 的綠色報告。
- chart 拒絕沒有 digest、全 0 的佔位 digest、或 tag 不是 40 位 sha 的設定；CI 也一樣（佔位 digest 是錯誤，不是警告）。
- Apporo 的 pin（`deploy/apporo-k3s.yaml`）不在 prod PR 裡跟著改：「Apporo checks」只警告，Apporo 等 WOOW 正式站換好之後，另開 PR 改成同一個 pin（[APPORO-K3S.md](APPORO-K3S.md)〈跟著 WOOW 改〉）。
- PaaS 的 develop 一律用 merge commit：feature branch 的 image 只給 stg 驗收用；**合併後 stg 與 prod 都改釘 develop 合併 commit 的 sha 與 digest**。

### 輪替：AP／OP（180 天，或疑似外洩時立刻）

順序是「先有新的、再換、最後才撤舊的」，中途代理一直拿得到有效的 PAT。stg 經 port-forward 時所有呼叫都算 127.0.0.1 的同一個 CT 桶（20 次／20 分），先看 `kubectl -n new-api-stg exec deploy/newapi-valkey -- valkey-cli GET rateLimit:v2:ip:CT:127.0.0.1` 與 `TTL`；第 1 步與第 5 步各約 6–7 格，必要時分兩個視窗做。

1. 建新 PAT 並換掉 Secret（**不要**加 `--rotate`：它會先撤舊的，代理重啟前就斷線）：

   ```bash
   kubectl -n new-api-stg port-forward svc/newapi 3301:3000 &
   scripts/bootstrap_service_account.py --base http://127.0.0.1:3301 --root-creds ~/.config/newapi-stg/root-credentials \
     --svc-user wpsvc-stg --svc-creds ~/.config/newapi-stg/service-account \
     --namespace new-api-stg --secret newapi-proxy-pats --label stg
   ```

2. `kubectl -n new-api-stg rollout restart deploy/newapi-proxy && kubectl -n new-api-stg rollout status deploy/newapi-proxy`
3. 把新的到期日寫進 `deploy/woow-k3s-stg.yaml` 的 `proxy.apExpiresAt`／`proxy.opExpiresAt`（Secret annotation `woowtech.io/ap-expires-at`、`woowtech.io/op-expires-at`，unix 秒；到期日不是機密，只讀這兩個 annotation，不要整包印 annotation——裡面還有 token hint），走 PR 後 `helm upgrade`。
4. 確認：`:8081/readyz` 的 `ap_days_left`／`op_days_left` 約 180，`ready:true`；以 CRON 金鑰打一次 AP `GET /api/user/<服務帳號 id>` 是 200。
5. 撤舊的：同第 1 步的指令加 `--revoke-stale`（只撤這個 label 底下、token hint 和 Secret 裡不同的 AP／OP；找不到現用的那把就整個拒絕，不會撤到現用的）。

prod（NA-05）：root 有 2FA，第 1、5 步在瀏覽器做（建 PAT、從 stdin `kubectl replace` Secret、撤舊 PAT），第 2–4 步相同。

**到期前沒有任何提醒**：平台只在管理員按後台的〔Test connection〕時讀一次 `/readyz`，不寄信、不告警（DESIGN §7.3 寫的 14 天前告警沒有實作）。所以三套的到期日都由負責人記在行事曆上，提前（建議 30 天）照上面的步驟輪替。日期以各自 values 的 `proxy.apExpiresAt`／`opExpiresAt`（unix 秒）為準，每次輪替後連同下表一起改；2026-11-18 的這一組：

| 環境 | values | AP／OP 到期 |
|---|---|---|
| stg | `deploy/woow-k3s-stg.yaml` | 2027-04-14（三套裡最早） |
| 正式站 | `deploy/woow-k3s.yaml` | 2027-04-23 |
| Apporo | `deploy/apporo-k3s.yaml` | 2027-05-17（Apporo 每日同步用的 PAT 也是這天，[APPORO-K3S.md](APPORO-K3S.md)〈AP／OP 到期日〉） |

### 輪替：簽章金鑰（WEB／CRON）

代理接受清單內任一把、Odoo 只用第一把簽，所以先讓代理認得新的、再讓 Odoo 改用新的、最後拿掉舊的；簽章不會中斷。值只在變數與 0600 暫存檔裡。

**簽章金鑰的函式（只定義，不讀也不改任何東西）**：下面 stg 的步驟、〈正式站與 Apporo〉，以及〈升版〉第 4 步契約測試的 export 都用這幾個函式。先在同一個 shell 貼上這一段：它只定義函式，不會呼叫 kubectl。讀值與輪替都在之後另外貼的段落裡。

- `k <kid>`：產生一把新的 `kid:secret`。
- `cur <ns> <secret> <key>`：那個 key 的值，只進變數、不印出。kubectl 只輸出 JSON，交給 python 取一個 key，**不用 `-o jsonpath`／`go-template`**：template 一出錯，kubectl 會把整個 Secret（含所有值）印出來（2026-11-17 事故）。Secret 或 key 不在、值是空的、或不是 `kid:secret[,kid:secret]`，都以 exit 1 停下，訊息裡沒有值。
- `setkeys <ns> <secret> <key>=<value> …`（正式站與 Apporo 用）：`kubectl patch` 只換這幾個 key，其他 key 與 label 不動。寫入前再檢查每個值的格式，不對就整個不改；`kubectl patch` 失敗時回傳失敗（不會被後面的刪暫存檔蓋掉）。
- `keys <ns> <secret>`：只列出 key 的名稱。

```bash
k() { printf '%s:%s' "$1" "$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"; }
# cur <ns> <secret> <key>: that key's value, only ever into a variable (never printed).
# kubectl hands python the Secret as JSON on a pipe. Missing Secret or key, empty, or not
# kid:secret[,kid:secret]: exit 1 with a message that has no value in it.
cur() {
  kubectl -n "$1" get secret "$2" -o json 2>/dev/null | python3 -c '
import base64, json, re, sys
try:
    value = base64.b64decode(json.load(sys.stdin)["data"][sys.argv[1]], validate=True).decode()
except Exception:
    value = ""
pair = r"[A-Za-z0-9_-]{1,64}:[A-Za-z0-9_-]{32,256}"
if not re.fullmatch(pair + "(," + pair + ")*", value):
    sys.exit("cur: " + sys.argv[1] + ": Secret or key missing, empty, or not kid:secret[,...] (value not shown)")
print(value)' "$3"
}
# setkeys <ns> <secret> <key>=<value> ...: merge-patch only these keys. Every value must be
# kid:secret[,kid:secret] ([A-Za-z0-9_:,-], no JSON escaping needed), or nothing is patched.
# The values go through printf, a shell builtin, into a 0600 temp file: never into argv, never
# into last-applied-configuration. Returns kubectl patch's status.
setkeys() {
  local ns=$1 s=$2 f kv sep= rc=0 pair='[A-Za-z0-9_-]{1,64}:[A-Za-z0-9_-]{32,256}'
  shift 2
  for kv in "$@"; do
    [[ ${kv#*=} =~ ^$pair(,$pair)*$ ]] || { echo "setkeys: ${kv%%=*}: empty or not kid:secret[,...]; nothing patched" >&2; return 1; }
  done
  f=$(mktemp)
  { printf '{"stringData":{'
    for kv in "$@"; do printf '%s"%s":"%s"' "$sep" "${kv%%=*}" "${kv#*=}"; sep=,; done
    printf '}}'; } > "$f"
  kubectl -n "$ns" patch secret "$s" --type merge --patch-file "$f" || rc=$?
  shred -u "$f" 2>/dev/null || rm -f "$f"
  return $rc
}
keys() { kubectl -n "$1" get secret "$2" -o json 2>/dev/null | python3 -c 'import json, sys; print(*sorted(json.load(sys.stdin).get("data", {})))'; }
```

下面的指令是 stg 的：stg 兩個 Secret 都只有 `web`／`cron`，可以整份重建。**正式站與 Apporo 不可照抄**：它們的 Odoo 端 Secret 還放著 Fernet 金鑰，整份重建會把它刪掉。改用本節最後〈正式站與 Apporo〉的做法。

第 1、2 步放在 `( set -euo pipefail … )` 裡、先把四個現用值讀齊：讀不到任何一個就什麼都不改，不會寫出 `web=,<新>` 這種值。

```bash
# 先在這個 shell 貼上〈簽章金鑰的函式〉
(
  set -euo pipefail
  umask 077; f=$(mktemp); trap 'shred -u "$f" 2>/dev/null || rm -f "$f"' EXIT
  stamp=$(date +%Y%m%d%H%M%S); nw=$(k web-$stamp); nc=$(k cron-$stamp)   # 重跑也不會重複 kid
  # 先讀齊四個現用值
  pw=$(cur new-api-stg newapi-proxy-hmac web); pc=$(cur new-api-stg newapi-proxy-hmac cron)
  ow=$(cur paas-stg-system paas-stg-newapi-proxy-client web | cut -d, -f1)
  oc=$(cur paas-stg-system paas-stg-newapi-proxy-client cron | cut -d, -f1)
  # 1. 代理端：現用在前、新的在後
  printf 'web=%s,%s\ncron=%s,%s\n' "$pw" "$nw" "$pc" "$nc" > "$f"
  kubectl -n new-api-stg create secret generic newapi-proxy-hmac --from-env-file="$f" --dry-run=client -o yaml \
    | kubectl -n new-api-stg replace -f -
  kubectl -n new-api-stg rollout restart deploy/newapi-proxy
  kubectl -n new-api-stg rollout status deploy/newapi-proxy
  # 2. Odoo 端：新的放第一把（Odoo 用它簽），舊的留在後面
  printf 'web=%s,%s\ncron=%s,%s\n' "$nw" "$ow" "$nc" "$oc" > "$f"
  kubectl -n paas-stg-system create secret generic paas-stg-newapi-proxy-client --from-env-file="$f" --dry-run=client -o yaml \
    | kubectl -n paas-stg-system replace -f -
)
```

子 shell 停在半途時和〈正式站與 Apporo〉一樣：只做完第 1 步無害（代理新舊都接受、Odoo 仍用舊的簽），修好原因後整段重跑。

3. 重啟所有讀這份金鑰的 Odoo（env 只在啟動時讀）：prod `kubectl -n paas-system rollout restart deploy/paas-odoo-platform deploy/paas-odoo-platform-cron`（Odoo 端是 `paas-system/paas-odoo-platform-llm` 的 `proxy-auth-web`／`proxy-auth-cron`，不是 stg 的 `web`／`cron`；prod 的第 1、2、5 步用本節最後〈正式站與 Apporo〉的做法）；stg 是每個開了 LLM 的沙盒 Odoo（LLM-01b 的 `WOOW_LLM_SANDBOX` 沙盒）——rollout restart 它的 Odoo deployment，或重建沙盒。
4. 等舊 kid 不再出現（access log 每行都有 `kid`）：`kubectl -n new-api-stg logs -l app.kubernetes.io/component=proxy --since=10m --tail=-1 --prefix | grep -c '"kid":"<舊 kid>"'` 連續幾分鐘都是 0。**`--tail=-1` 不能省**：用 `-l` 選 pod 時，`--tail` 預設只取每個 pod 最後 10 行，`--since` 也救不回來，算出來的次數會太少，看起來像已經歸零（2026-11-18 實測 Apporo 兩個 proxy pod 24 小時的 log：不加只拿到 20 行，加了是 602 行）。
5. 代理端拿掉舊的（新的那把就是 Odoo 端清單的第一把），再重啟一次（同一個 shell，〈簽章金鑰的函式〉還在）：

   ```bash
   (
     set -euo pipefail
     umask 077; f=$(mktemp); trap 'shred -u "$f" 2>/dev/null || rm -f "$f"' EXIT
     ow=$(cur paas-stg-system paas-stg-newapi-proxy-client web | cut -d, -f1)
     oc=$(cur paas-stg-system paas-stg-newapi-proxy-client cron | cut -d, -f1)
     printf 'web=%s\ncron=%s\n' "$ow" "$oc" > "$f"
     kubectl -n new-api-stg create secret generic newapi-proxy-hmac --from-env-file="$f" --dry-run=client -o yaml \
       | kubectl -n new-api-stg replace -f -
     kubectl -n new-api-stg rollout restart deploy/newapi-proxy
     kubectl -n new-api-stg rollout status deploy/newapi-proxy
   )
   ```

   Odoo 端的舊值留著無害（不會拿來簽），下次輪替時自然被擠掉。

**正式站與 Apporo**：Odoo 端的 Secret（正式站 `paas-system/paas-odoo-platform-llm`，Apporo `apun/apun-newapi-llm`）同一份裡還有 `fernet-keys`，兩個 Odoo pod 都讀它、不是 optional。照上面 stg 的 `create … | replace` 只放兩把簽章金鑰，會把 `fernet-keys` 和 label 一起刪掉：Odoo 重啟後起不來（`CreateContainerConfigError`；兩個 Deployment 都是 Recreate，舊 pod 先停），Fernet 金鑰沒有離線備份就救不回來。所以這兩套一律用 `kubectl patch` 只換那兩個 key，其他 key 與 label 不動。

這段和上面 stg 的寫法只差在寫入：用 `setkeys()`（`kubectl patch`）只換兩把簽章金鑰，不用 stg 的 `create … | replace`。讀值一樣用 `cur()`；第 1、2 步一樣放在 `( set -euo pipefail … )` 裡，先把四個現用值讀齊才開始改：任何一步失敗就停在那裡，不會把 `web=,<新>` 這種值寫進正式站，也不會在代理還不認得新金鑰時改 Odoo 端。新產生的金鑰隨子 shell 一起消失。

```bash
# 先在這個 shell 貼上〈簽章金鑰的函式〉
P=new-api O=paas-system S=paas-odoo-platform-llm        # Apporo: P=new-api-apporo O=apun S=apun-newapi-llm
(
  set -euo pipefail
  stamp=$(date +%Y%m%d%H%M%S); nw=$(k web-$stamp); nc=$(k cron-$stamp)   # a re-run never repeats a kid
  # Read all four current values first: nothing is changed unless every one is there.
  pw=$(cur $P newapi-proxy-hmac web); pc=$(cur $P newapi-proxy-hmac cron)
  ow=$(cur $O $S proxy-auth-web | cut -d, -f1); oc=$(cur $O $S proxy-auth-cron | cut -d, -f1)
  # 1. Proxy side: current first, new last
  setkeys $P newapi-proxy-hmac "web=$pw,$nw" "cron=$pc,$nc"
  kubectl -n $P rollout restart deploy/newapi-proxy
  kubectl -n $P rollout status deploy/newapi-proxy
  # 2. Odoo side: new first (Odoo signs with it), old after; fernet-keys untouched
  setkeys $O $S "proxy-auth-web=$nw,$ow" "proxy-auth-cron=$nc,$oc"
  keys $O $S   # must print: fernet-keys proxy-auth-cron proxy-auth-web
)
```

- 子 shell 停在半途時：只做完第 1 步也無害（代理同時接受新舊兩把，Odoo 仍用舊的簽），修好原因後整段重跑即可：會再產生一組新的，kid 帶到秒，不會和上一組重複（代理拒絕重複的 kid，起不來）。
- 第 3 步：重啟兩個 Odoo。正式站同上；Apporo 是 `kubectl -n apun rollout restart deploy/apun-odoo-cron deploy/apun-odoo`。兩套的 Odoo 都是 Recreate，重啟時網站會短暫中斷：Apporo 是官網，要排在台北 15:00–18:00 並先通知。
- 第 4 步相同，namespace 換成 `$P`，一樣要加 `--tail=-1`。
- 第 5 步：代理端只留 Odoo 端的第一把（同一個 shell，〈簽章金鑰的函式〉與 `P`／`O`／`S` 還在）：

  ```bash
  (
    set -euo pipefail
    ow=$(cur $O $S proxy-auth-web | cut -d, -f1); oc=$(cur $O $S proxy-auth-cron | cut -d, -f1)
    setkeys $P newapi-proxy-hmac "web=$ow" "cron=$oc"
    kubectl -n $P rollout restart deploy/newapi-proxy
    kubectl -n $P rollout status deploy/newapi-proxy
  )
  ```

- 這段指令（2026-11-18 版，當時函式寫在這段裡面，和現在的〈簽章金鑰的函式〉逐字相同）在 `dev-sandbox-*` 用假的 Secret 照抄跑過，只換了 `P`／`O`／`S` 那一行：
  - 第 1、2、5 步之後兩邊的金鑰順序都對，`fernet-keys` 與 label 不變，也沒有 `last-applied-configuration`。
  - Odoo 端少了 `proxy-auth-cron`、代理端 `web` 是空值、Odoo 端的 Secret 不在、代理端的 Secret 改不動（`immutable`）：四種都在改任何東西之前就停下。兩個 Secret 的 resourceVersion 不變，proxy 沒有重啟，暫存檔沒有留下，訊息裡也沒有值。
  - 第 1 步做完、第 2 步失敗（Odoo 端改不動）：停在那裡，代理端是舊＋新、Odoo 端沒動。整段重跑之後代理端三把、kid 都不同，Odoo 端換成最新那把在前；第 5 步後代理端只剩那一把。
  - 同樣輸入，2026-11-17 的舊版在前兩種情況會照樣跑完，寫進 `proxy-auth-cron=<新>,` 與 `web=,<新>`。
  - 用 stg 的 `create … | replace` 重建，`fernet-keys` 和 label 都會不見（2026-11-17 在沙盒實測）。
- 2026-11-18 15:00（台北）WOOW 正式站照這段輪替過一次，全程約 16 分鐘：
  - 第 1、2 步後兩邊的 kid 順序都對；第 3 步重啟兩個 Odoo，中斷約 30 秒；
  - 第 4 步加了 `--tail=-1` 後，舊 kid 約 10 分鐘歸零，之後連續 4 次檢查都是 0；
  - 第 5 步後 proxy 只剩新 kid，新 cron kid 回 200、沒有 4xx。Fernet 金鑰沒有輪替。

### break-glass

只有負責人以 `helm upgrade --set proxy.breakGlassUntil=<unix 秒>` 開啟，最多 24 小時（chart 與代理都會擋），用完設回空字串（`helm upgrade -f deploy/woow-k3s*.yaml` 即恢復）。

## NA-06 stage-first Access／WAF／DNS preflight

管理面只經 Cloudflare Access 或受控 `kubectl port-forward`，`newapi_admin.py` 維運走 port-forward。正式守線仍須驗收，不能因根頁 200、裸 403 或 stg NXDOMAIN 宣告完成。

新增唯讀工具與 Elmo 的 UI 配置／回復順序見 [NA06-CLOUDFLARE-PREFLIGHT.md](NA06-CLOUDFLARE-PREFLIGHT.md)。`cf-exposure.py` 預設完全離線，僅 stage；token 待 Elmo 提供私有檔，沒有 Cloudflare mutation。舊 `cf-tunnel.sh tunnel/dns` 仍會寫入，不能拿來當 preflight。

`check-exposure.sh` 現在必須帶 `--team-domain TEAM.cloudflareaccess.com`；匿名與禁用路由只將確切 team 的 Access login 302 記為可辨識 Access 證據。403/401/404 無法由 status 分辨 Access/WAF/origin，會保守失敗等待人工事件對照。完整 NA-06 尚需 relay、U12、具名登入、內部代理與 stage→prod gate，不能用任何單一 status 替代。
