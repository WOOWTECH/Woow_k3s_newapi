# Token Plan 的獨立 staging relay

此設定只供 staging 預備專用 New API。合併後，現有正式站與共用 staging 使用原來的 values，不會啟用新服務。這版刻意保留供應商出口與 Odoo 客戶端的斷點。即使部署成功，會員也無法透過此設定購買或推論。

## 離線檢查

在 repo 根目錄執行。預覽只顯示資源種類。切勿混用共用站的 values。

```sh
helm template token-plan-relay-stg chart -n new-api-token-plan-stg \
  -f deploy/token-plan-private-stg.yaml | grep '^kind:'
python3 -B -m unittest discover -s scripts/tests -p test_token_plan_private_chart.py
```

三個條件須同時成立，包括 release `token-plan-relay-stg`、namespace `new-api-token-plan-stg` 和 `tokenPlanPrivate.enabled=true`。兩個名稱均保留給這個環境。請全新建立獨立 release，不可將舊的共用 release 改為私有模式。

## 元件與資料流

| 路徑 | 允許範圍 |
|---|---|
| Odoo web 至 HTTPS 邊界 | 只接受 `paas-stg-system` 裡的 `paas-odoo-platform-stg` server Pod。Service 443 轉往 8443。Odoo 的出站權限另在 CD 管理。 |
| HTTPS 邊界至 relay | 只轉送帶 Authorization 的 `POST /v1/chat/completions`。New API 驗證 token。拒絕額外路徑和查詢參數，關閉 Nginx 轉送重試，保留 `X-Oneapi-Request-Id`。 |
| relay 至儲存 | 單一 rc.44 master，只可連本 release 的 PostgreSQL、Valkey 和叢集 DNS。預設不接共用 New API、管理代理、Cloudflare 或 LiteLLM。 |
| relay 至供應商 | 無授權出口。仍需另案加入只指向專用供應商轉接服務的規則與限額。Nginx 關閉重試只保證此一層。 |

## 實際部署前

1. 檢查專屬 namespace、節點與儲存副本位置。資料庫與備份各要求 2 GiB PVC，另計副本及回退保留。確認沒有其他策略開放額外流量。不得在同一 namespace 放置不受信任的工作負載。
2. 依維運流程以 `kubectl create` 預建獨立的 `token-plan-relay-stg-secrets`。欄位為 `SESSION_SECRET`、`CRYPTO_SECRET`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD`。私有 chart 不建立、讀取或覆寫其內容。不得用 apply，勿將值放入 Git、Helm values 或驗收報告。備份可能包含通道及用戶憑證，應按密鑰等級限制備份卷存取，驗證還原。
3. 在相同 namespace 準備 cert-manager 的 `Issuer/token-plan-stg-private-ca`。確認叢集 DNS 後綴為 `cluster.local`。憑證 SAN 必須為 `token-plan-https.new-api-token-plan-stg.svc.cluster.local`，目標 Secret 是 `token-plan-https-tls`。輪替後對 Nginx 做受控重新載入或滾動更新，再驗證服務實際送出的新序號。TCP 就緒探針只表示端口可用。
4. 先透過受控的內部管理管道完成專用初始化。禁止公開管理端。建立專用推論身分和單一群組，只放行核准模型，讀回 `RetryTimes=0`、禁用備援、關閉自動加值、設定硬性額度和單一通道。不要對共用站套用設定檔。
5. Odoo 的上游 Base URL 預定為 `https://token-plan-https.new-api-token-plan-stg.svc.cluster.local/v1`。連線使用的 Requests Session 設定 `trust_env=False`，須確認實際載入的 CA 信任鏈。以錯誤 SAN、未知 CA、無法連線、429、502 及斷線驗證不重送。從 web 驗合法路徑，從 cron 和其他 namespace 驗拒絕，並檢查實際 CNI 有效規則。
6. 新的供應商轉接服務、Odoo 端權限與目錄、真人同意及價目須分開核對。兩款以上模型完成會員預扣、relay 明細、供應商實扣與交付對帳後才可開放多模型試點。失敗或回執不完整時先查帳，不重送，禁止轉扣按需點數。

## 回退

只有程式碼合併時，還原本 PR 即可。若已部署，先撤除新增客戶端接線並停新請求，逐筆保存待查記錄及核對已售權益。保留原始 Secret、資料庫、備份和付款證據，依已核准的維護及還原程序處理。不得直接把私有 release 的旗標改為 false 或切回共用 values。
