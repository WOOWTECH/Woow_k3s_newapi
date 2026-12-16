# Token Plan 離線額度覆核

[覆核程式](../scripts/token_plan_review.py) 讀取已去識別化的本機 JSON，輸出差異、缺證項目和人工處理候選。請在共用工單或公開儲存庫只使用合成資料。真正的覆核匯出和原始證據留在受控位置。

## 人工處置候選

所有候選均須先核實同意。整批若缺配對摘要、出現孤立消費列、模型不符、已結算卻無消費列，或已釋放卻有消費列，則全批只列差異供人工查明。

| 證據 | 建議處置 |
|---|---|
| 平台拒收錯誤模型，預扣尚未結算，轉送帳本有正扣額，供應商實扣已獨立核實，並確認未交付 | 由平台承擔供應商成本，經雙人簽核後人工釋放預扣。會員扣額為零。 |
| 上游 402，完整轉送帳本無該筆消費列及孤立消費列，供應商確認未執行且不收費，並確認未交付 | 經雙人簽核後人工釋放預扣。單靠 402 或查無消費列時繼續待查。 |
| 已結算且確認交付，會員事前同意已核實，供應商實扣已獨立核實，同一用量和費率基礎可逐筆重算取整差異 | 保留原結算，簽核取整差異，避免重做或追加扣額。 |
| 摘要缺失或重複、模型不符、供應商證據不足、交付不明或缺少收費同意 | 人工查明。不得靠金額或時間相近來配對、跨筆沖銷、改扣其他餘額或自動釋放。 |

未交付的會員不應被扣額。通知會員預扣狀態、預計回覆時間和結案結果。期限到仍缺證時，交由帳務主管處理人工補償和供應商爭議，避免無聲補扣或長期擱置。

## 整理證據

- 使用同一環境、專用帳戶和結清時段的完整匯出，檢查是否還有在途、重試或延遲入帳。兩份帳本都要有相同的 `environment`、`window_digest`，以及布林值 `dedicated: true`、`complete: true`。環境只接受 `staging` 或 `production`。每個檔案最多 64 KiB，每個帳本最多 200 列。窗口摘要應在匯出端綁定環境、帳戶和時段。模型使用兩份帳本一致的 `model/<64 位小寫十六進位假名>`。收據只提供可跨表比對的 64 位小寫 SHA-256 摘要。平台缺收據填 `null`。
- [證據範例](../scripts/tests/token_plan_fixtures/example-evidence.json) 可省略。提供時按同環境和時段下的請求摘要逐筆填寫。事件使用 `alias_rejected`、`upstream_402`、`success` 或 `unknown`。以完整有效回覆的交付證據確認 `delivered` 或 `not_delivered`。狀態碼及不完整串流不足以證明交付。會員在請求前同意適用條款與費率後，才可填 `consent: verified`，否則填 `not_verified` 或 `unknown`。
- 帳務以供應商獨立紀錄核實執行模型、用量、快取及原幣別實扣後，才可填 `supplier: debit_verified`。有明確未執行且不收費結論時，填 `no_execution_no_charge`。只持有轉送帳本或回覆摘要時，填 `unknown`。
- 以每百萬 token 的整數 quota 費率計算 `(prompt - cached) × input_rate + cached × cache_rate + output × output_rate`。平台逐筆向上取整。確認轉送帳本採相同的用量及費率、逐筆向下取整之後，才填 `cost.basis_verified: true`。核實無快取時填 0，缺值時將整份 `cost` 留為 `null`。一單位差距本身不能證明取整。
- 維運與帳務獨立簽核，記錄證據來源、政策版本、會員通知與擬議處置。人工執行前重讀原帳本，核對請求摘要、預扣狀態與金額，確認案件未結案，再記錄操作人、時間和前後狀態。

## 從儲存庫根目錄重跑

使用 [合成平台帳本](../scripts/tests/token_plan_fixtures/example-plan.json)、[合成轉送帳本](../scripts/tests/token_plan_fixtures/example-relay.json) 和上方證據範例。範例 CLI 預期退出碼為 1。

```sh
python3 -B scripts/token_plan_review.py \
  scripts/tests/token_plan_fixtures/example-plan.json \
  scripts/tests/token_plan_fixtures/example-relay.json \
  scripts/tests/token_plan_fixtures/example-evidence.json
python3 -B -m unittest discover -s scripts/tests -p test_token_plan_review.py
ruff check --no-cache scripts/token_plan_review.py scripts/tests/test_token_plan_review.py
```

輸出列號從 1 起算，對應各自匯出順序。CLI 只回報固定診斷、狀態和數值，省略模型、摘要與檔案路徑。退出碼 0 表示所提供證據未見例外，1 表示需人工覆核或簽核候選，2 表示輸入無效。所有結果都僅供覆核。程式只能檢查摘要格式與證據是否自洽，無法驗證實際交付、同意、供應商扣款或證據來源。切勿將憑證、原始請求 ID、會員資料或請求內容放進輸入。
