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
- 先核實兩邊採相同的有效用量、倍率及費率，才可填 `cost.basis_verified: true`。目前只覆核 New API v1.0.0-rc.44 與 v1.0.0-rc.53 普通文字倍率計費（兩版這段計算相同；rc.53 只多了 Claude 快取 token 與 12 小時快取寫入，仍在下列人工核對範圍），須逐筆填該筆實際 relay 版本 `cost.relay_version: "v1.0.0-rc.44"` 或 `"v1.0.0-rc.53"`，和 `cost.relay_billing_mode: "text_ratio"`，並確認該筆有可計費 token、模型與群組的合成倍率非零，且無額外獨立費項。固定價、階梯價、快取寫入、工具、多模態或額外收費，均交人工核對。舊格式、缺少版本或計費路徑、或無法核實用量基礎時只列人工覆核。可將 `cost` 留為 `null`。
- `prompt` 是已核實且大於零的總輸入 token，已包含 `cached` 所列的快取讀取 token。只有獨立證據確認沒有快取讀取時才填 `cached: 0`。`output` 是兩邊計費使用的完整輸出 token，包含已計入該總數的推理 token。欄位語義不明、快取是否已算入輸入不明、或用量缺失時，留 `cost: null`。使用已含實際生效倍率的每百萬 token 整數 quota 費率，按 `((prompt - cached) × input_rate + cached × cache_rate + output × output_rate) / 1,000,000` 逐筆重算。
- 平台向上取整。rc.44／rc.53 在上述適用範圍內四捨五入，恰好半單位向上，結果為零時補至 1 quota。遇到 relay 上限飽和或帳本數值不符，繼續人工覆核。輸出 `relay_expected_quota` 是 relay 的預期值。一單位差距本身不能證明取整，兩邊的預期整數相同時也不列為取整差異。 [rc.44 文字計費](https://github.com/QuantumNous/new-api/blob/v1.0.0-rc.44/service/text_quota.go#L316-L342) · [rc.53 文字計費](https://github.com/QuantumNous/new-api/blob/v1.0.0-rc.53/service/text_quota.go) · [十進位取整](https://github.com/QuantumNous/new-api/blob/v1.0.0-rc.44/common/quota_math.go#L136-L147)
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
