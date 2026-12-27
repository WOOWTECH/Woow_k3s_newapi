# Token Plan 的獨立私有 relay

現有正式站與共用 staging 繼續使用原來的 values。合併不會部署或啟用新服務。兩套私有環境使用不同資料庫、備份、工作階段密鑰、通道及簽發者。即使部署成功，這份設定仍未開放供應商出口與 Odoo 客戶端，會員無法透過它購買或推論。

| 項目 | staging | 正式 |
|---|---|---|
| Helm release | `token-plan-relay-stg` | `token-plan-relay-prod` |
| Namespace | `new-api-token-plan-stg` | `new-api-token-plan-prod` |
| Values | `deploy/token-plan-private-stg.yaml` | `deploy/token-plan-private-prod.yaml` |
| `tokenPlanPrivate.enabled` | `true` | `true` |
| `tokenPlanPrivate.production` | `false` | `true` |
| HTTPS 允許來源 | `paas-stg-system` 的 `paas-odoo-platform-stg` server | `paas-system` 的 `paas-odoo-platform` server |
| 執行時 Secret | `token-plan-relay-stg-secrets` | `token-plan-relay-prod-secrets` |
| 站內 Issuer | `token-plan-stg-private-ca` | `token-plan-prod-private-ca` |
| 憑證 SAN | `token-plan-https.new-api-token-plan-stg.svc.cluster.local` | `token-plan-https.new-api-token-plan-prod.svc.cluster.local` |

## 離線檢查

在 repo 根目錄執行。預覽只顯示資源種類。切勿混用共用站的 values。

```sh
helm template token-plan-relay-stg chart -n new-api-token-plan-stg \
  -f deploy/token-plan-private-stg.yaml | grep '^kind:'
helm template token-plan-relay-prod chart -n new-api-token-plan-prod \
  -f deploy/token-plan-private-prod.yaml | grep '^kind:'
python3 -B -m unittest discover -s scripts/tests -p 'test_token_plan_*chart.py'
```

每次只使用表中同一欄的 release、namespace、values 和身分。兩套名稱均為保留名稱。請全新建立獨立 release，不可將舊的共用 release 改為私有模式。先完成 staging 驗收，再以相同的映像摘要驗證正式環境。請勿將 staging 的 Secret、CA、資料庫或使用者搬到正式環境。

正式私有 relay 使用 staging 私有 relay 已實跑的映像：v1.0.0-rc.53（`sha256:23e75ce0…`，token-plan-relay-stg Helm rev 3，2026-12-25 起）。2026-12-26 本人同意以 stg 實跑證據取代 NA-03 契約報告（PROD-ALIGN D1／§4.1-9），所以 rc.53 沒有 `tests/contract/reports/` 報告；先前的 rc.44 依據是[完整契約報告](../tests/contract/reports/v1.0.0-rc.44_3947d2b08d08.json)。執行 `python3 -B tests/contract/gate_check.py --base-ref origin/main` 檢查共用站的映像配對，再以正式私有 Helm 測試（`test_prod_uses_the_staging_proven_relay_image`）核對正式與 staging values 渲染出相同的 relay 摘要。另須實測正式私有網路、憑證及計費。

## 元件與資料流

| 路徑 | 允許範圍 |
|---|---|
| Odoo web 至 HTTPS 邊界 | 只接受上表對應環境的 server Pod。Service 443 轉往 8443。Odoo 的出站權限另在 CD 管理。 |
| HTTPS 邊界至 relay | 只轉送帶 Authorization 的 `POST /v1/chat/completions`。New API 驗證 token。拒絕額外路徑和查詢參數，關閉 Nginx 轉送重試，保留 `X-Oneapi-Request-Id`。 |
| relay 至儲存 | 單一 rc.53 master，只可連本 release 的 PostgreSQL、Valkey 和叢集 DNS。預設不接共用 New API、管理代理、Cloudflare 或 LiteLLM。 |
| relay 至供應商 | 無授權出口。仍需另案加入只指向專用供應商轉接服務的規則與限額。Nginx 關閉重試只保證此一層。 |

## 實際部署前

下列步驟以 staging 為例。正式部署請改用表中正式欄的名稱、憑證與來源，Base URL 使用 `https://token-plan-https.new-api-token-plan-prod.svc.cluster.local/v1`。不要讓 cron、共用代理或另一個環境存取私有入口。先確認命名空間預設拒絕所有進出流量，再建立服務。在接通前核對 [推論程序與獨立入帳要求](TOKEN-PLAN-SERVICE.md)，並分別驗證停購、停派送和清帳。沒有獨立逐筆入帳時保持銷售與派送關閉。

1. 檢查專屬 namespace、節點與儲存副本位置。資料庫與備份各要求 2 GiB PVC，另計副本及回退保留。確認沒有其他策略開放額外流量。不得在同一 namespace 放置不受信任的工作負載。
2. 依維運流程以 `kubectl create` 預建獨立的 `token-plan-relay-stg-secrets`。欄位為 `SESSION_SECRET`、`CRYPTO_SECRET`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD`。私有 chart 不建立、讀取或覆寫其內容。不得用 apply，勿將值放入 Git、Helm values 或驗收報告。備份可能包含通道及用戶憑證，應按密鑰等級限制備份卷存取，驗證還原。
3. 在相同 namespace 準備 cert-manager 的 `Issuer/token-plan-stg-private-ca`。確認叢集 DNS 後綴為 `cluster.local`。憑證 SAN 必須為 `token-plan-https.new-api-token-plan-stg.svc.cluster.local`，目標 Secret 是 `token-plan-https-tls`。輪替後對 Nginx 做受控重新載入或滾動更新，再驗證服務實際送出的新序號。TCP 就緒探針只表示端口可用。
4. 先透過受控的內部管理管道完成專用初始化。禁止公開管理端。建立專用推論身分和單一群組，只放行核准模型，讀回 `RetryTimes=0`、禁用備援、關閉自動加值、設定硬性額度和單一通道。不要對共用站套用設定檔。
5. Odoo 的上游 Base URL 預定為 `https://token-plan-https.new-api-token-plan-stg.svc.cluster.local/v1`。連線使用的 Requests Session 設定 `trust_env=False`，須確認實際載入的 CA 信任鏈。以錯誤 SAN、未知 CA、無法連線、429、502 及斷線驗證不重送。從 web 驗合法路徑，從 cron 和其他 namespace 驗拒絕，並檢查實際 CNI 有效規則。
6. 新的供應商轉接服務、Odoo 端權限與目錄、真人同意及價目須分開核對。兩款以上模型完成會員預扣、relay 明細、供應商實扣與交付對帳後才可開放多模型試點。失敗或回執不完整時先查帳，不重送，禁止轉扣按需點數。

## 回退

只有程式碼合併時，還原本 PR 即可。若已部署，先撤除新增客戶端接線並停新請求，逐筆保存待查記錄及核對已售權益。保留原始 Secret、資料庫、備份和付款證據，依已核准的維護及還原程序處理。不得直接把私有 release 的旗標改為 false 或切回共用 values。
