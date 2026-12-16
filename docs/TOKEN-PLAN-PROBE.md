# Token Plan 隔離供應商驗收

此工具在維運端直接呼叫 OpenRouter，限 staging 測試。它能查驗供應商路由、回覆、費用與專用金鑰用量差額。它不經過會員、New API 或 LiteLLM，不會扣會員點數，也無法單獨證明端到端計費正確。CI 只跑離線測試。

## 先預覽

在儲存庫根目錄執行。預覽不讀取金鑰，不連網。

```sh
python3 -B scripts/token_plan_probe.py
python3 -B -m unittest discover -s scripts/tests -p 'test_token_plan*.py'
```

| 執行順序 | 模型 | 唯一端點 | 每百萬 token 美元，輸入／輸出／快取讀取 |
|---|---|---|---|
| 1 | deepseek/deepseek-v4.1-flash | wafer/us | 0.05／0.48／0.018 |
| 2 | z-ai/glm-5.3-flash | z-ai/fp8 | 0.15／0.50／0.03 |
| 3 | minimax/minimax-m3 | minimax | 0.30／1.20／0.06 |

價格屬於本次驗收條件。若上游調價、端點或收費項目改變，停止並重新審查。不要沿用這張表當作會員售價。預檢摘要同時綁定價目、路由和完整請求參數，舊版預檢不可沿用。

| 模型 | 推理設定 | 最多輸出 tokens | 回覆後的輸入覆核線 |
|---|---|---:|---:|
| DeepSeek | 關閉 | 8 | 128 |
| GLM | 低，不回傳推理內容 | 256 | 128 |
| MiniMax | 低，不回傳推理內容 | 256 | 256 |

GLM 的舊設定曾收到 HTTP 400，未取得原因。降低推理強度並增加輸出上限後，測試收到完整 JSON，仍須逐項比對明細。MiniMax 即使是固定短句也可能回報超過 128 個輸入 tokens，含快取。這些界線只影響驗收工具。低推理與隱藏推理內容仍可能產生計費 tokens。[OpenRouter 推理設定](https://openrouter.ai/blog/tutorials/reduce-token-usage-ai-agents/)

## 準備一次性金鑰

1. 指定一位獲授權的操作者。在 [OpenRouter](https://openrouter.ai/settings/keys) 建立名稱為 `woow-token-plan-stg-1216` 的全新一般推論金鑰，限額 US$0.03，不自動重設，停用 BYOK，禁止共用。不得使用正式金鑰、管理金鑰或共享代理。先獨立確認名稱、用途和額度，在控制台確認無 BYOK 憑證或自動使用 BYOK 的路由，再於終端輸入金鑰名稱確認。不可單靠 [金鑰查詢](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-api-key) 斷定用途或 BYOK 設定。工具核對操作者的確認紀錄、金鑰遮罩及各次回覆的 BYOK 狀態。
2. 在可信任的互動終端使用已驗證的 `kubectl` context `woow-k3s`。下面的指令會讀取不回顯的輸入，僅在 `paas-stg-system` 建立同名、不可變的 Secret，包含 `api-key` 和操作者確認欄位 `operator-confirmed`。同名物件已存在時停止。請勿把金鑰寫到命令列、環境變數、日誌、工單或聊天。
3. 預檢讀取指定 Secret 並查詢供應商中繼資料，不會送出推論。請先確認操作者也能在該 namespace 建立 ConfigMap。

```sh
bash scripts/token_plan_secret.sh
python3 -B scripts/token_plan_probe.py --preflight
```

## 付費實測

只有取得付費測試授權且預檢通過後才執行。使用同一台主機、同一帳號和同一金鑰。第一階段依序送出 DeepSeek、GLM，各一次。兩筆都核對成功再執行第二階段的 MiniMax 一次。

```sh
python3 -B scripts/token_plan_probe.py --paid-pair
```

```sh
python3 -B scripts/token_plan_probe.py --paid-minimax
```

- 固定短文字及上表輸出上限，單一 [供應商路由](https://openrouter.ai/docs/guides/routing/provider-selection)，關閉 fallback。要求端點支援推理設定、65,536 上下文及 4,096 輸出。依[公開 API 定義](https://openrouter.ai/openapi.json)，以十進位字串限制輸入、輸出及單次附加費。快取讀取未提供獨立上限，僅能在送出前查價並於事後重算。客戶端不重新導向、不重送推論。若有嘗試明細，核對單筆成功、供應商、正式模型代號及 BYOK。未回報明細時，內部重試次數及內部端點 ID 仍待獨立佐證。專用金鑰限額是上游控制，無法保證排除在途請求或延遲入帳。
- 每次送出前，先在私有目錄 `~/.woow-token-plan-staging-1216` 獨占建立紀錄，再以 create 在 staging 建立同名加 `-attempt-0`、`-attempt-1` 或 `-attempt-2` 的不可變 ConfigMap。這些標記只含用途及身分摘要。若任一步失敗或結果不確定，停止。不可刪除標記來重跑。
- 回覆須符合指定模型、供應商、文字格式、原生 token、快取、[generation](https://openrouter.ai/docs/api/api-reference/generations/get-generation) 與餘額差。每筆 US$0.001 和上表輸入量是事後異常判定線。聊天回覆只接受原模型名。明細若使用已釘選的日期版代號，必須另有單一供應商成功紀錄及相同版本。明細若標為串流，維持待查。取得明細後，`check-序號.json` 僅存比對結果，不能取代通過收據。
- 首次查明細前等 3 秒。只有 HTTP 404 或用量和餘額均停在原值，才分別以 1、2、4 秒間隔補查同一個 GET。限額和支出按十進位精確核對。餘額若有浮點尾差，須同時符合實際浮點相減結果與絕對誤差界線。模型、快取、完結狀態、延遲或費用不符都可能已產生供應商費用。請保留紀錄，依時段和請求識別碼摘要人工核對，勿重送。
- 核對結束後先撤銷專用金鑰，依核准的保存與清理程序處理測試物件。會員端另依[逐筆對帳說明](TOKEN-PLAN-REVIEW.md)覆核。未確認費用不可自動補扣或解凍。正式放行仍需獨立的會員端到端測試、價格覆核和部署驗收。

## 收到完整回覆但驗收失敗時

固定短句測試取得有效聊天回覆、用量與費率重算相符，且識別摘要未重複時，工具才開始查明細。即使明細失敗，也會用同一把專用金鑰查詢餘額，不再次提交推論。檢查較早就失敗時，可能只有預留標記或回覆識別摘要。缺少紀錄不能推論供應商沒有收費。

| 檔案與欄位 | 判讀 |
|---|---|
| stream_requested、complete_chat | 前者記錄本次請求的串流選項，後者表示已取得結構完整、正常結束的聊天 JSON。兩者僅描述供應商與驗收工具之間的交換，不能證明會員已收到答案。 |
| streamed、stopped、not_cancelled、no_byok | 來自獨立的生成明細。即使收到完整 JSON，仍須看到明確的非串流、正常完成、未取消且未走 BYOK。串流標示為真、缺值或型別錯誤都要停下。無法取得明細時，這組欄位會缺席。[聊天請求](https://openrouter.ai/docs/api/api-reference/chat/send-chat-completion-request)及[生成明細](https://openrouter.ai/docs/api/api-reference/generations/get-generation)是兩個不同觀測點。 |
| answer | 只有 exact 通過固定文字測試。whitespace、case、punctuation、other 僅提示差異種類，不儲存實際答案。此限制不適用於一般聊天內容。 |
| check 的 attempt_count、audit_failure | 先將明細的嘗試次數與核對錯誤代號寫入磁碟，再查餘額。查不到明細時不推斷供應商試了幾次。 |
| balance 的 delta_usd、balance_matches、balance_failure | 僅代表本次專用金鑰的最後有效觀測與起始用量差額、是否符合聊天報價及查詢錯誤代號。無有效查詢時不寫差額，比對結果為 null。尚未入帳的零差額不代表免費。 |

只有 receipt 檔案表示這一筆供應商測試通過。若缺收據，維持人工覆核，禁止重送、釋放會員預扣或啟動下一筆。下一筆還會核對前一筆收據的 strict-chat-v2 版本、兩份證據的 SHA-256 和相同回覆摘要。舊收據不可延用，也不可手動補寫。
