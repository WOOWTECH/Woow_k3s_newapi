# Token Plan 的 LiteLLM 三模型驗收

這套工具供維運者在 staging 執行。它不會建立訂單、結清會員扣款或啟用正式站。既有 [私有服務](TOKEN-PLAN-SERVICE.md) 仍走原本的供應商驗證流程。合併這份變更不會部署服務。

## 權限與操作順序

1. 用獨立的 Woowtech LiteLLM MCP 管理連線檢查三條路由，各模型只能有一個已核准的 OpenRouter 對應。先用現有 `token_plan_probe.endpoint` 檢查公開端點能力、供應商和價格。價格不符就停止，不改共享路由。
2. 透過 `litellm_generate_key` 建立獨立 staging 虛擬金鑰。別名格式為 `woow-token-plan-stg-` 加 4 至 10 位數字。只授權下表三個模型，期限 1 天，預算 US$0.03，無重設，6 RPM，16,384 TPM。同名鍵存在就停止。由受控程序在記憶體中接收，直接寫入測試命名空間的不可變 Secret。不要把管理憑證、金鑰、請求內容或完整 MCP 回應放入原始碼、命令列和日誌。
3. 用該鍵驗證 `/v1/models` 只回傳下表三項。由管理端查回零用量、無既有支出和對應的鍵摘要。供應商端價格與代理服務的預設價目可能不同。以每次回覆的實際用量對照下表計算。
4. 建立 `token_plan_litellm_pilot.StagingPilot(host, key, alias)`。host 從受信任的服務設定取得，不含協定或路徑，程式會比對指定站台的摘要。先保存 `balance_used_nano()`，並確認該批次獨占金鑰。對每個模型各執行一次 `probe(model, claim=claim)`，使用固定的非串流文字題。請求不提供會員輸入，也不接受自訂下游 URL。
5. 呼叫者必須實作同步的 `claim(model, before_nano, estimated_nano)`。在送出前持久保存金鑰識別、批次與模型的唯一紀錄，檢查未結案與累計預留費用。只有首次寫入且儲存成功才回傳 True。估算以固定測試題最多 256 個輸入 token 為前提，不能作為正式硬上限。逾時、驗證失敗或程序中斷時保留紀錄，只查帳，不重送。
6. 另以管理端的 `litellm_spend_logs` 指定該鍵 SHA-256 並關閉 summarize，核對完整區間，避免日期篩選漏列。每批最多三筆，先驗證範圍及完整性，用 Decimal 解析小數。將 `spend_rows(records, expected_key_digest=...)` 的結果與回覆摘要交給 `compare_batch(receipts, rows, before_nano=..., after_nano=...)`。費用單位為十億分之一美元。等候管理端和專用鍵自身讀取的累計金額均更新後再比對。金額有差異或缺少回覆時保留待查，禁止據此向會員補扣。
7. 驗收完用 `litellm_block_key` 停用本批次的專用金鑰並回讀。保留必要的去識別結果供對帳。不要動其他金鑰或共用路由。

| LiteLLM 模型 | 指定供應商 | 每百萬輸入／輸出／快取讀取 token 的美元價格 |
|---|---|---|
| deepseek/deepseek-v4.1-flash | Wafer | 0.05 ／ 0.48 ／ 0.018 |
| z-ai/glm-5.3-flash | Z.AI | 0.15 ／ 0.50 ／ 0.03 |
| minimax/minimax-m3 | Minimax | 0.30 ／ 1.20 ／ 0.06 |

## 能確認的範圍

比對項目包含回覆 ID 摘要、模型、供應商、用量、快取讀取計價、回覆費用、逐筆支出和金鑰累計差額。若 MCP 未提供串流或代理快取狀態，結果會列出未知筆數。代理快取狀態與模型輸入快取的 token 數是兩個欄位。

LiteLLM 的逐筆與累計金額可能不同步，兩者都屬於同一套內部帳本。結果裡的 `independent_supplier_posting` 固定為 false，不能拿來結清正式交易。正式接線另需私有通道、獨立預算預留和供應商入帳資料，並完成會員交易驗收。

離線測試可在專案根目錄執行 `python3 -B -m unittest discover -s scripts/tests -p 'test_token_plan_litellm*.py'`。
