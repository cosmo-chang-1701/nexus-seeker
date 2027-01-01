# GEX 牆突破／跌破判讀與 T+1 推播引擎收斂技術規格書（自選標的，未校準）

## 1. 核心哲學與適用市場環境

使用者提供的操作框架主張：價格穿越做市商 GEX 牆之後，只有在**做市商避險行為由均值回歸（逆勢對沖）轉為順勢追價**時，突破或跌破才具備延續性；否則只是流動性掃蕩（誘多／誘空）。框架以三道關卡檢驗這件事：

1. **15 分鐘價量**：實體 K 棒、相對量能、全日預估量。
2. **盤中期權流向、Skew 與牆位局部 GEX**：主力是在封頂／承接，還是在追價。
3. **T+1 OCC 結算**：隔日未平倉量變化（ΔOI）、牆位移徙與 GEX 遲滯 1.10。

本規格把框架轉成系統實際握有的資料所能執行的版本，並**如實揭露沒有實作的部分**（見 §5.4）。系統對外的命名刻意保守：盤中通過全部關卡稱為「突破候選／跌破候選」（待 T+1），T+1 通過稱為「確認突破／確認跌破」。所有門檻皆為 `PRE_CALIBRATION`（未校準），在 `wall_break_events` 前向蒐集足夠樣本、完成校準之前，不得把判讀結果視為已驗證的訊號。

### 1.1 為何被突破的是「前一交易日收盤牆」

edge 約每 30 分鐘重算一次 CallWall（只取履約價 $> \text{Spot}$）與 PutWall（只取履約價 $< \text{Spot}$）（`nexus_edge_scraper/gex_scraper.py`）。實測 MU 的 CallWall 在 2026-10-28 一天內於 970／980／1000 之間跳動：牆永遠位於現價之外，因此「收盤價高於**當前** CallWall」在定義上不可能發生。

因此被突破的牆必須是**固定下來的舊牆**：每次 30 分鐘掃描把 `(symbol, 今日)` 的牆 upsert 進 `wall_anchor`，隔日讀取 `trade_date < today` 的最新一列作為錨定牆（anchor wall）。只有當該列恰為**前一個 NYSE 交易日**（`market_time.get_last_completed_trading_date`）時才進行偵測；停機後或標的晚加入而過期多日的錨點不使用。

---

## 2. 數學模型與量化推導

### 2.1 穿越緩衝（Penetration Buffer）

以 15 分鐘真實 K 棒的 Wilder ATR(14) 為尺度；ATR 缺失時退回牆價百分比：
$$
\text{buffer} = \begin{cases} 0.5 \times \text{ATR}_{15m} & \text{ATR 可用} \\ 0.5\% \times w & \text{ATR 缺失} \end{cases}
$$
其中 $w$ 為錨定牆價位。

### 2.2 觸發條件

CallWall $w_c$ 與 PutWall $w_p$，$C_t$、$H_t$、$L_t$ 為已確認 15 分鐘 K 棒的收盤、最高、最低：

- `CLOSE_BEYOND`（BREAKOUT）：$C_t \ge w_c + \text{buffer}$；（BREAKDOWN）：$C_t \le w_p - \text{buffer}$。
- `WICK_REJECT`：$H_t \ge w_c + \text{buffer}$ 但 $C_t < w_c$（或 $L_t \le w_p - \text{buffer}$ 但 $C_t > w_p$），一律判為 FAKE（誘多／誘空）。
- 收盤落在緩衝帶內：不觸發。

### 2.3 相對量能與全日預估量

$$
\text{RVOL} = \frac{V_t}{\overline{V}_{\text{同時段}}} \ge 1.5
$$
同時段基準缺失時，退回前 20 根 K 棒均量。全日預估量以 390 分鐘常規時段的已過比例外推（比例下限 0.05）：
$$
\hat{V}_{\text{day}} = \frac{V_{\text{cum}}}{\max(\text{elapsed}/390,\ 0.05)} \ge 1.3 \times \text{SMA}_{20}(V_{\text{daily}})
$$

### 2.4 盤中判定（Kleene 三值邏輯）

各關卡取值 $\{\text{PASS}, \text{FAIL}, \text{UNKNOWN}\}$（✅❌❔），以三值邏輯組合（False 支配 AND、True 支配 OR；UNKNOWN 不會被當成通過或失敗）：

$$
\text{BREAKOUT} = \text{body} \wedge \text{rvol} \wedge \text{day\_volume} \wedge \text{flow} \wedge \text{skew} \wedge \text{local\_gex}
$$
$$
\text{BREAKDOWN} = \big( (\text{body} \wedge \text{rvol} \wedge \text{day\_volume}) \vee \text{local\_gex} \big) \wedge \text{flow} \wedge \text{skew}
$$

跌破方向的負 GEX 加速器可取代量能關卡，與來源框架的偽代碼一致。結果 True → CANDIDATE（突破候選／跌破候選，待 T+1）；False → FAKE；Unknown → UNDETERMINED。

### 2.5 各關卡判定

| 關卡 | BREAKOUT | BREAKDOWN |
|:---|:---|:---|
| `body` | 陽線實體 | 陰線實體 |
| `flow`（UOA） | 收盤上方有高信心 OTM `STO CALL`（排除 `DTE <= 2` 之 `WEEKLY_PIN_NOISE`）→ FAIL（封頂）；否則有 `BTO CALL` → PASS；否則 UNKNOWN | 收盤下方有 OTM `STO PUT` → FAIL（承接）；否則有非 Whale_Hedge 的 `BTO PUT` → PASS；否則 UNKNOWN |
| `skew`（$\text{IV}_{\text{OTM Put}} - \text{IV}_{\text{OTM Call}}$ 的百分位 $p$） | $p \le 50$ PASS；$p > 80$ FAIL（惟透過 `is_long_gamma_sqz_callwall_exempt()` 同時滿足 `LONG_GAMMA`＋日線 `SQZ` 擴張〔`sqz_momentum > 0` 且 `is_sqz_expanding` 非 `False`〕＋動態 `CallWall` 向上重錨定，且當 `spot > 0` 與 `gamma_flip > 0` 皆可用時滿足 `spot >= gamma_flip`，方得豁免改判為 `UNKNOWN`（中性））；其餘 UNKNOWN | $p > 80$ PASS；$p \le 50$ FAIL；其餘 UNKNOWN |
| `local_gex`（舊牆處淨 GEX） | $> 0$ PASS | $< 0$ PASS（助跌）；$\ge 0$ FAIL（正 GEX 托盤） |

`flow` 的方向（兩個方向皆適用）由 UOA `action` 標籤以子字串辨識 BTO／STO（如 `買入開倉 (BTO - Ask)`），MIDPOINT 等無方向者忽略。價差的賣出腿（除非為收權利金結構）與跨式腿不計入 `flow`；已被穿越的價位亦排除。`BREAKOUT` 方向並透過共用述詞 `is_weekly_pin_noise_sto` 排除 `DTE <= 2`（或標記為 `WEEKLY_PIN_NOISE`）的週選 `STO CALL` 釘住雜訊，避免末日／近週收租單誤觸發中線物理封頂 `FAIL`。備援（過期）的 Skew 一律 UNKNOWN。**與推播引擎 STO Call DTE 三分桶之銜接**：本表 `flow` 關卡負責單日盤中 `wall_break_events` 突破判定（已同步排除 `DTE <= 2` 週選釘住雜訊）；在推播引擎中（[`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.22），STO Call 物理封頂另依 DTE 切分為 `WEEKLY_PIN_NOISE`（DTE 0–2，週五收盤解鎖）、`INTRAWEEK_PRESSURE`（DTE 3–4，週五收盤解鎖）與 `MIDTERM_TWO_STAGE`（DTE $\ge 5$，盤中暫列 `PROVISIONAL_CAP_WARNING`、經盤後 16:15 ET 複核與次日 08:45 ET OI 增量驗證後僅 `CONFIRMED_HARD_CAP` 構成 Tier 1／RS 龍頭零股／通道 4 硬封頂阻擋）。**`BREAKOUT` 高 `skew`（$p > 80$）強結構豁免**：當標的透過共用 SSOT 函式 `is_long_gamma_sqz_callwall_exempt()` 同時符合 `LONG_GAMMA`（$\text{NetGEX} > 0$）、日線 `SQZ` 動能擴張（`sqz_momentum > 0` 且 `is_sqz_expanding` 非 `False`；若 `is_sqz_expanding is False` 則拒絕豁免）與動態 `CallWall` 向上重錨定，且通過現價與 Gamma Flip 位置檢核（當 `spot > 0` 與 `gamma_flip > 0` 皆可用時須滿足 `spot >= gamma_flip`，否則拒絕豁免；`wall_break_service` 於新鮮 GEX 下優先取 `symbol_gex.gamma_flip`／`zero_gamma`，缺值時以 `estimate_symbol_gamma_flip(profile, bar.close)` 估算大於 0 者）時，`BREAKOUT` 方向之 `skew` 關卡由 `FAIL` 改判為 Kleene 三值中性 `UNKNOWN`（避免高 Skew 直接以 False 支配整條 AND 式而誤判為 `FAKE`，並可銜接 T+1 確認與大盤轉正後晉升第一順位追蹤；不記為 `PASS`，因高 Skew 仍屬保護性對沖而非低 Skew 確認）。

### 2.6 T+1 確認

$$
\Delta\text{OI} = \text{OI}_{T+1}(w,\ \text{exp}_T) - \text{OI}_{T}(w,\ \text{exp}_T) \le 0 \;\Rightarrow\; \text{PASS}
$$
其中 $w$ 為舊牆、$\text{exp}_T$ 為事件日 GEX 所用到期日，T+1 對同一到期日重讀；該到期日已過期則為 UNKNOWN。

GEX 遲滯（僅 BREAKOUT）：
$$
\text{GEX}(w_{\text{new}}) \ge 1.10 \times \max\big(\text{GEX}(w_{\text{old}}),\ 0\big) \quad \text{且} \quad \text{GEX}(w_{\text{new}}) > 0
$$
若兩日 GEX 到期日不同或任一日不明，遲滯判為 UNKNOWN（edge 的 GEX 只涵蓋最近到期日，週選換月會使牆機械式位移）。

`hold`：T+1 現價仍位於舊牆之外。

最終判定：盤中 FAKE 維持 FAKE；其餘對各檢核取三值 AND：False → FAKE（翻假）、True → CONFIRMED、Unknown → UNDETERMINED。

結算時效：待結算事件只能在事件日之後的第一個 NYSE 交易日結算（`T1_MAX_SESSION_GAP = 1`，以 `market_time.count_nyse_sessions_after` 計，假日不算、半日市算）。已逾期（相隔 $\ge 2$ 個交易日，例如長期停機或標的被移除後重新加入）者標記為 `EXPIRED`（逾期未結算），只紀錄、不評估、不推播，也不計入該輪的結算清單。今日非交易日（相隔 0）或日曆計算失敗時維持 pending，不得過期。

**逾期清掃（03:00 ET 維護）**：上述判定只在標的被深度掃描且取得非過期 GEX 時才會執行；已離開自選清單或 GEX 長期過期的事件永遠輪不到。因此 03:00 ET 維護另以 `expire_stale_pending_t1_events()` 把事件日早於今日 7 個日曆日、`t1_verdict` 仍為空的 `CLOSE_BEYOND` 事件寫成 `EXPIRED`，標籤「逾期未結算（未再掃描）」（`t1_gates_json` 記 `{"reason": "stale_sweep"}`，`t1_trade_date` 維持空值，因為從未做過結算掃描）。

---

## 3. 決策邏輯與狀態機 / 流程圖

**快速偵測路徑（15m K 收盤對齊）**：除了 :10/:40 深度掃描，`IntradayScanPipeline._run_wall_break_fast_loop` 在 :03/:18/:33/:48 ET 以深度掃描快取的 `WatchlistEvaluation`（年齡上限 40 分鐘，更舊代表深度掃描被跳過、GEX 快照不可信，改由下一次深度掃描的最近 2 根 K 棒補偵測）重跑偵測，把 15m K 收盤後的延遲由 10–25 分鐘壓到約 3 分鐘。快速路徑使用 `WallBreakMonitor(detect_only=True)`：**不寫今日錨點、不做 T+1 結算**（兩者只屬於深度掃描，今日牆以當日最後一次深度掃描為準），不新增任何期權鏈／GEX 抓取（僅在預檢觸及錨點牆時才與深度路徑一樣抓 15m K 線），判定門檻不變。深度掃描進行中時快速路徑略過。兩條路徑可能偵測同一事件，但 `wall_break_events` 的 `UNIQUE(symbol, trade_date, direction, trigger_kind)` 與 `INSERT OR IGNORE` 保證只有真正新增者進入推播，不會重複。**收盤後 16:03 補跑一輪**（半日市 13:03）：最後一根常規盤 15m K 棒（15:45–16:00）在 16:00 才定案，盤中最後一輪（15:48）只看得到 15:30 棒，因此快速路徑在 `market_time.is_within_post_close_window()`（收盤後 15 分鐘內，NYSE 行事曆，週末／假日不成立）內額外放行一輪；16:18 起不再執行，深度掃描 `_run_loop` 收盤後仍待機。錨點參考日一律取「今日場次之前最近一個已收盤交易日」（以今日 00:00 ET 呼叫 `get_last_completed_trading_date`），盤中與收盤後一致，否則收盤後會把前一交易日的錨點誤判為過期。獨立開關 `WALL_BREAK_FAST_PASS_ENABLED`。

```mermaid
flowchart TD
    Scan([IntradayScanPipeline 每 30 分鐘 :10/:40 ET]) --> Fresh{edge GEX 新鮮且至少一面牆大於 0?}
    Fresh -- 是 --> Upsert[upsert wall_anchor 今日牆]
    Fresh -- 否 --> SkipUp[不寫入錨點]
    Upsert --> T1{有待結算事件且已過 10:00 ET 且 GEX 非過期?}
    SkipUp --> T1
    T1 -- 是 --> Age{距事件日幾個 NYSE 交易日?}
    Age -- 1 --> Settle[T+1 結算: ΔOI / 遲滯 / hold]
    Age -- 2 以上 --> Expired[EXPIRED: 只紀錄不推播]
    Age -- 0 或日曆失敗 --> Pending
    T1 -- 否 --> Pending[事件維持 pending]
    Settle --> Anchor
    Pending --> Anchor{錨點為前一個 NYSE 交易日?}
    Anchor -- 否 --> End([本輪略過偵測])
    Anchor -- 是 --> Pre[precheck: get_quote 日高低是否越過牆 ± buffer]
    Pre -- 未越過 --> End
    Pre -- 越過 --> Trig[detect_wall_break_triggers: 最近兩根已確認 15m K 棒]
    Trig --> UOA[抓取 UOA 與 Skew / 局部 GEX]
    UOA --> Gate[關卡: body / rvol / day_volume / flow / skew / local_gex]
    Gate --> Verdict{Kleene 判定}
    Verdict -- CANDIDATE --> Rec1[寫入 wall_break_events<br/>盤中候選 DM 已退役]
    Verdict -- FAKE / UNDETERMINED --> Rec2[僅寫入 wall_break_events]
    Settle --> Final{T+1 判定}
    Final -- CONFIRMED 跌破 --> Rec4[僅更新事件列<br/>T+1 跌破 DM 已退役]
    Final -- CONFIRMED 突破 --> Card[T+1 進場卡 P1 / P2<br/>收斂至 push_engine_p1_entry / push_engine_p2_watch]
    Final -- FAKE / UNDETERMINED --> Rec3[僅更新事件列]
```

### 3.1 推播政策（自 `v106` 起收斂至統一推播引擎）

**僅推播 T+1 確認突破（`CONFIRMED` `BREAKOUT`）進場／觀察卡**：原獨立通知頻道 `alpha_wall_break` 已於遷移 `v106` 退役，盤中 `CANDIDATE` 突破候選／跌破候選 DM 與 T+1 `CONFIRMED` 跌破（`BREAKDOWN`）DM 一併移除（不再建構盤中候選或跌破通知）。`wall_anchor` 寫入、`wall_break_events` 盤中偵測與 T+1 結算、`FAKE`／`UNDETERMINED` 分類記錄以及 `_check_live_stop_touches` 均完整保留，作為推播引擎通道（`push_engine_ch1.py`／`push_engine_ch1_inputs.py`）與事後校準（`wall_break_report.py`）的資料基礎。T+1 `CONFIRMED` 的突破事件一律改以 §3.3 的進場／觀察卡呈現，並收斂派發至 `push_engine_p1_entry`（P1）與 `push_engine_p2_watch`（P2／FUND）。

### 3.2 使用者操作規則（來源框架，非系統驗證）

下列決策矩陣與劇本為**使用者提供的操作規則**，用語沿用來源框架；系統只實作其中的判定與（真實案例的）劇本指令推播，並未驗證其績效。

| 框架分類 | 條件摘要 | 系統對應 |
|:---|:---|:---|
| 真突破 | 收盤站上舊 CallWall 且量能、流向、Skew、局部 GEX 皆支持，T+1 ΔOI 與遲滯確認 | 盤中 CANDIDATE → T+1 CONFIRMED（內部紀錄碼 `TRUE_BREAKOUT`） |
| 假突破 | 影線刺穿後收回、或封頂流向／量能不足／Skew 不支持 | FAKE（記錄、不推播） |
| 真跌破 | 收盤跌破舊 PutWall 且量能或負 GEX 加速、承接缺席、Skew 偏空 | 盤中 CANDIDATE → T+1 CONFIRMED（內部紀錄碼 `TRUE_BREAKDOWN`） |
| 假跌破 | 影線下刺後收回、或正 GEX 托盤／承接出現 | FAKE（記錄、不推播） |

`TRUE_BREAKOUT`／`TRUE_BREAKDOWN` 是與來源框架對齊的內部紀錄碼，並非系統宣稱的已驗證結論。

劇本指令（§五）中，推播只包含真實案例，兩個方向各自的指令如下：

- **突破**：嚴禁追高現貨與在突破點賣低履約價 Covered Call；T+1 定案後依 5 道風控閘門判定是否放行進場（§3.3）；零股期維持零期權賣方操作。
- **跌破**：嚴禁左側接刀，嚴禁在負 GEX 助跌區賣任何 CSP；保持 100% 現金／BOXX，待恐慌出清、VIX $\ge 22$ 且下方出現新的正 GEX 承接底牆後才進入評估。此方向不發買進指令。

框架對假突破／假跌破的處置指令（例如反向操作）列於此處僅供使用者參考，系統不推播。

### 3.3 T+1 進場卡（僅 BREAKOUT 的 CONFIRMED 事件，收斂至推播引擎）

T+1 定案為 CONFIRMED 的突破事件統一派發為「進場卡」：以 5 道風控閘門、T+1 結構再核對與資金試算決定 P1（准入買點，經 `push_engine_p1_entry` 推播）或 P2（觀察名單，經 `push_engine_p2_watch` 推播）。跌破方向與盤中候選已不再發送 DM（僅寫入 `wall_break_events` 供資料記錄）。系統不代為下單；所有門檻未經校準。

#### 3.3.1 五道閘門（缺值與非有限值一律 fail-closed）

$S$ 為評估快照現價，$W$ 為 DTE ≥ 5 CallWall（`load_entry_call_wall`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.9.1；不是突破偵測用的 edge 即時 CallWall），$A$ 為 $\text{ATR}_{15m}$。每股風險與停損：
$$
R = \max(2.5\,A,\ 2.0\% \times S),\qquad \text{Stop} = S - R,\qquad s = R/S
$$
$$
\text{headroom} = \frac{W - S}{S} \ge 1.5\%,\qquad \text{RR} = \frac{W - S}{R} \ge 1.50,\qquad 2.0\% \le s \le 8.0\%
$$

| # | 閘門 | 通過條件 |
|:---|:---|:---|
| ① | 宏觀體制 | 體制 A（`route_regime`，以 SPY 代理相對 Gamma Flip 的緩衝 $\ge 0\%$）；體制未知即不通過 |
| ② | 靜默防火牆 | 交易日、非半日市、正規時段內；不在 09:30–10:00 ET 開盤點差期、10:00–10:15 ET 首輪例行限價執行期（僅放行白名單排程執行）與 10:15–11:30 ET 動能斷層期（09:30–11:30 ET 全程不放行新倉）；不在總經黑窗（美國 Tier-1 事件前 8 小時／Tier-2 事件前 4 小時起，至事件後 30 分鐘；日曆未知即不通過）；且通過公共否決鎖（`evaluate_common_vetoes`，通道 CH1） |
| ③ | 大週期動能 | 擠壓矩陣 $W > 0$ 且 $3D > 0$（嚴格以數值判定，不因日線擠壓狀態為 `⚪ 解除`／`Release` 而否決，與推播引擎 [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.21 數值不變式一致） |
| ④ | 新牆空間與 R/R | $W > S$、$A$ 可用、headroom $\ge 1.5\%$ 且 RR $\ge 1.50$ |
| ⑤ | 停損寬度 | $s$ 可計算且落在 2.0%–8.0% |

$W$ 只在閘門①②③⑤與 §3.3.2 結構核對全部通過時載入（`t1_needs_room_wall`）；未載入時閘門④記「未評估（其他閘門或結構核對未通過）」。載入後缺值或為紙牆時閘門④不通過（列出缺口原因並寫 log），只發 P2，不退回 edge 牆。

併入閘門②的公共否決鎖：距財報 0–2 個美東日曆日；GEX 使用快取、年齡未知或超過 30 分鐘；$A$ 不可用；Max Pain 降級或缺失；現價相對 Max Pain 的偏離（以現價為分母，$(S-MP)/S$）超過 15%，痛點取 DTE ≥ 5 的第一個到期日（見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.9）；現價無效。

數學註記：因 $R \ge 2.0\% \times S$ 恆成立，$s$ 的 2.0% 下限不可能被觸發，閘門⑤只有 8.0% 上限有實際作用。同理，RR $\ge 1.50$ 隱含 headroom $\ge 3.0\%$，閘門④的 1.5% 空間下限實際上不會單獨擋下任何案例。

**財報日查詢**：T+1 評估另以失敗即拋出的查詢向資料源確認下一個財報日（不讀寫日曆服務的快取），並與評估快照帶入的財報日比較，取美東今日（含）起最近者做財報隔離；已過去的日期忽略。

- 查詢失敗（含 429、逾時、斷線；回應格式不符，即非物件、缺 `earningsCalendar` 鍵，或該值不是清單也不是空值；任一回傳條目的日期缺漏或無法解析）：閘門②不通過，只發 P2，阻擋行為「財報日查詢失敗，無法確認財報隔離（fail-closed）」。快照帶入的財報日若落在隔離期，財報隔離原因並列顯示。
- 查詢成功但沒有財報日（例如 ETF），且快照也沒有：閘門②仍放行，只在 P1 卡第 5 項標示「財報日未知（請自行確認）」。

#### 3.3.2 結構再核對

閘門之外另行核對（不計入 5 道閘門，但未通過即不得發 P1）：現價 $\ge$ 舊牆，且 edge 即時 CallWall $>$ 舊牆（突破偵測用牆，非 DTE ≥ 5 牆）；任一數值缺失視為無法核對。結算時的結構數值快照整體缺失（結算時計算失敗，或升級時 `t1_metrics_json` 缺漏、無法解析、schema 不符）時不發 P1；快照內個別欄位（舊牆 OI、GEX 比等）缺值不擋 P1，卡上顯示「缺值」。

#### 3.3.3 資金試算、MDD 降檔、槽位與配置下限

僅在閘門全過且位於 T+1 當日確認期 11:30–15:20 ET（冬令 00:30–04:20／夏令 23:30–03:20 UTC+8）內試算。第一段原通道股數 $q_1$（上限）與 Tier 1 並行槽位上限依使用者的 30D 滾動回撤守門（`mdd_guard_service.get_effective_mdd_view`）決定（`RED_LOCKOUT` 或狀態未知一律 fail-closed 不發 P1；且 `pipeline.py` 在進入認領前已由 `is_red_lockout_active` 整張不推播、不認領）：

- **`NORMAL`**：$q_1 = \text{NORMAL\_STAGE1\_SHARES} = 30$ 股（一手 100 股中的 30 股）、並行槽位上限 `MAX_REGIME_A_SLOTS` = 2 檔。
- **`YELLOW_COOLDOWN`**：$q_1 = \text{YELLOW\_STAGE1\_SHARES} = 15$ 股（一手 100 股中的 15 股）、並行槽位上限 `YELLOW_REGIME_A_SLOTS` = 1 檔。

$$
\text{Limit} = \text{round}(S, 2),\quad \text{Buy}_0 = q_1 \times \text{Limit}
$$
$$
\frac{100 \times \text{Limit}}{\text{NAV}} \times 100\% \le \text{單一個股上限}
$$
$$
\text{MaxLoss} = q \times (\text{Limit} - \text{Stop}_{\text{final}})
$$

原通道股數的資金檢核全部通過後，才以 `entry_sizing.py` 定出出卡股數 $q \le q_1$ 與最終停損 $\text{Stop}_{\text{final}}$（上限表、公式與缺值處置見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.27；最小停損寬度 2.0%），並以 $q$ 重算籌資。股數資料讀取逾時（`T1_SIZING_TIMEOUT_SECONDS` = 15 秒）或失敗、停損或股數無法計算、$q < 1$、重算籌資被拒，一律改發 P2。

**體制、個股槽位與主題／板塊額度**：生效體制套用收盤遲滯狀態，遲滯警戒態或 `B_HOLD`（需正規盤收盤緩衝 ≥ +0.50%）不發 P1；另須通過全帳戶個股 8 檔硬頂，股數再與細分主題／GICS 大板塊剩餘額度取小（分類或市值未知即阻擋）。見策略文件 11 §2.4.1、§2.25。緩衝不一致時卡片附跨面板提示。

**槽位口徑（`_count_slots_sync`）**：僅計入「曾對該使用者送出 T+1 P1 准入卡（`wall_break_t1_sent.tier = 'P1'`）**且**目前仍持有非零股數（排除現金等價物與 −1x／−3x ETF，並排除待評估標的自身）」的標的數；若存在事件列已於 180 天後遭清除、無法辨識標的之 P1 紀錄且仍有其他未知歸屬持股，或任一持股讀取失敗／缺值，皆回傳 `None`（fail-closed 阻擋 P1）。

買進款由 `fund_entry` 依「超出下限的可動用現金 → 超出 BOXX 下限的 BOXX → 未被 CC 鎖定的 SPY／QQQ」籌措（硬下限缺口達最低行動金額即拒絕；軟下限不足時改由核心籌資），下限取自當下的體制配置目標（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26）。下列任一情況不給資金指令（P2）：帳戶快照有任何未知原因（持倉讀取失敗、BOXX 報價缺失、現金儲備未設定或讀取失敗、NAV 不完整或計算失敗等）；NAV 不可得；已持有該標的（持股不為 0）；MDD 狀態未知／紅燈、Tier 1 槽位已滿或未知、百股佔比超過單一個股上限；部位上限、最終停損或股數無法計算；籌資方案被拒（配置目標不可用、下限不足、擔保金未足額、資金不足、今日已有未反映的資金指令等）。送卡前先記同日資金指令帳本，記錄失敗即不送並退回認領。


選用的輪動部位（同模組，`load_account_snapshot(need_rotation_legs=True)`）：`rotation_legs` 固定回傳 SPY、QQQ、BOXX 三檔的帶號持股（讀取成功且無持倉列為 0）、價格、報價時間，以及被備兌買權（未到期或當日（美東）到期的空頭 call，每口 100 股、不足一口進位、不與多頭 call 抵銷）鎖住的股數。任一值未知為 None（鎖定股數未知須視為全數鎖定），不寫入 `unknown_reasons`；報價是否過期由呼叫端判定。同時回報 `short_put_collateral`：全部標的未到期（含當日（美東）到期）短 put 占用的擔保金（美元），裸賣為履約價 × 100 × 口數，僅同標的、同到期、較低履約價的多頭 put 可組成價差抵減（計算沿用 `market_analysis/payout_coverage.py`）；讀取成功且無 put 為 0。期權列讀取失敗、任一列資料無法解析或類型不是 call／put、任一 put 到期日無效，或未過期 put 的口數不是非零整數、履約價不是正數時，整個值為 None（已過期的 put 忽略）。未過期 put（多空皆計）的口數絕對值合計超過 5,000 時，值亦為 None（視為資料毀損，避免配對展開耗盡記憶體）。未要求時兩者皆為 None，不增加任何查詢。使用端為輪動決策與進場籌資（`services/core_rotation_service.py`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26）。

#### 3.3.4 版面

兩種卡的頁尾皆為「門檻未校準（PRE_CALIBRATION）｜事件日 <日期>」；標題下方為推播時間（UTC+8，附美股夏／冬令與盤前／盤中／盤後）與判定行。欄位值超過 Discord 上限時截斷並補「…」。

- **P1（綠色）**：標題以「🟢 [P1」開頭，標示准入買點、「T+1 確認突破・右側第一段 N%」（N = $q$，即佔百股的比例）與代號（確切字串以 `wall_break_entry.py` 為準）。欄位為「🧪 T+1 結構定案」與「📋 右側第一段建倉指令（固定 6 項執行參數）」：
  1. 標的與階段：`{SYM}｜Tier 1 右側第一段蓄力試單（目標百股 N% = N 股）`。
  2. 資金調度指令：籌資來源（使用現金與各檔賣出股數） → 限價買入 $q$ 股（佔總資金比例；提示下單後先更新持股與現金）。
  3. 硬停損單規格：成交後 30 秒內掛設單一張 STOP MARKET @ $\text{Stop}_{\text{final}}$（日線停損較緊時註明依據）。
  4. 實算盈虧比與最大虧損：R/R、目標 DTE≥5 頂牆、空間、單筆最大止損與佔總資金比例、股數說明（建議股數與以 % NAV 表示的瓶頸）。
  5. 合規確認標籤：零股禁開 CC 與 -3x 對沖｜當日准入推送計數（實際成交筆數請自行確認）｜`熔斷 X/3`｜現金情境｜通道 4 保留額度｜「同日停損鎖：無」｜非總經淨空窗｜**MDD 等級**（`正常`／`黃燈降檔 首段 15 股・單槽`／…）｜**Tier 1 槽位**（`used/max`）｜**BOXX＋現金**（`xx.x%（下限 ≥ y%）`，下限為配置目標）｜整組計 1 筆主動交易；若限價落於 `$150–$265` 加註「**中價位效率標的（$150–$265）**」；無財報日加註「財報日未知（請自行確認）」。
  6. 微觀結構與委託單：現價、Gamma Flip 與緩衝、Pin Magnet、edge 新頂牆（標「近月」）與 DTE≥5 牆位基準（含彙總到期日）。
- **P2（金色）**：標題「🟡 [P2 結構確認・暫列觀察名單] SYM（T+1 確認突破・不追價）」。判定為維持 100% BOXX、今日零下單。欄位為「🧪 T+1 結構定案（事實確認）」、「⛔ 阻擋進場硬鎖（命中 N 項否決條件）」與「📌 後續追蹤解鎖條件」（解鎖字樣為啟動右側第一段「上限 N 股」，N 不超過 MDD 等級股數與定股股數；閘門未過或無法定股時顯示 MDD 等級股數上限，定股為 0 股時改寫「股數依重估結果」）。

**同日停損鎖與未接線欄位**：同日停損鎖已接線 `MODE_LIVE`（盤中偵測多單停損觸價即寫入日狀態，卡片評估時讀取；當日已觸發或狀態讀寫失敗皆 fail-closed 降為 P2）。實際成交筆數系統仍不追蹤，卡片請使用者自行確認；熔斷只依系統已認領的 P1 張數計算。
**即期釘住標註（週四／週五）**：以 edge 的 `pin_noise`（契約見 [`../architecture/03_dual_service_and_proxy.md`](../architecture/03_dual_service_and_proxy.md) §2.6）呼叫 `classify_pin_noise`，比對對象為評估當下的 edge 即時 CallWall；判定規則見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.20（其與 STO Call DTE 0–2 桶 `WEEKLY_PIN_NOISE`／DTE 3–4 桶 `INTRAWEEK_PRESSURE`／DTE ≥ 5 `CONFIRMED_HARD_CAP` 之連動見同文件 §2.22）。四種狀態都**不影響閘門與 P1／P2 分級**：
- `NOISE`：P1 第 6 項附「Ex-Weekly 月線頂牆」與目標月線日期；P2 的結構定案欄多一行「即期釘住：當週 CallWall …｜剔除週選後月線 CallWall …」。
- `UNKNOWN`：僅 P1 第 6 項附「即期釘住資料未知」（P2 不顯示）。缺 `pin_noise`、資料過期或不完整等都屬此類；微觀結構輸入整體讀取失敗時，週四／週五同樣視為 `UNKNOWN`。
- `CLEAN`、`NOT_APPLICABLE`：不加任何文字。

#### 3.3.5 推送時點

只由 :10/:40 深度掃描處理；快速偵測路徑（`detect_only`）不結算也不升級。結算與進場評估都需要非過期的 GEX。

- **結算推送**：T+1 結算出 CONFIRMED 的當輪即評估並推卡（最早 10:00 ET）。10:00–10:15 ET 首輪例行限價執行期與 10:15–11:30 ET 動能斷層期內閘門②皆必不通過（10:00–11:30 ET 全段），故為 P2。若結算晚於 15:20 ET 且閘門全過，仍推 P2，卡上原因為「進場時窗：非 T+1 當日確認期 …，不發准入指令」。若結算恰好落在 11:30–15:20 ET 確認期內且閘門全過但因資金、停損鎖、結構數值或上限等條件降為 P2，其去重層級採 `FUND`。
- **確認期升級**：11:30–15:20 ET 的後續各輪重估當日已定案的 CONFIRMED 突破事件。僅在結構再核對通過、閘門全過且結構數值可讀回時推送：資金條件滿足為 P1，否則（資金不足、當日上限等）為 P2。閘門或結構未過則不推。

#### 3.3.6 去重與每日上限

- 持久去重表 `wall_break_t1_sent`（主鍵 `event_id, user_id, tier`；`tier` 為 `P1`／`P2`／`FUND`）。`P2` 為確認期外或閘門未過時結算的觀察卡，`FUND` 為升級時、認領 P1 撞上限時，或確認期（11:30–15:20 ET）內結算且全閘門通過但仍降為 P2 時的觀察卡，各最多一次。
- **先認領、後推送**（claim-before-send）：認領後若 `notify()` 拋出例外不釋放認領（寧可漏推，不重複下單指令）；若 `notify()` 明確回傳 `False`（推播未入列）則釋放該次認領（`release_t1_send`）。認領（含 P1 上限的單一 SQL）或已發查詢失敗時不推送；僅卡片組裝時讀取當日計數或同日停損鎖失敗會 fail-closed 降為 P2。
- 每位使用者每個 ET 日最多 `T1_DAILY_P1_CAP` = 3 張 P1，上限判斷與寫入為同一條 SQL（T+1 自身的第二道防線）。
- **與推播引擎共用換倉額度**：T+1 屬非通道 4。P1 須同時滿足共用計數（`push_engine_daily_state` 之 `DRY_RUN` 列）小於現金情境上限（A = 1、B = 2，缺值按 A；見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §5.2），否則降為 P2；共用計數讀取失敗同樣不發 P1。送出前以 `claim_active_trade` 原子認領，認領失敗或寫入例外即不推播；`notify()` 回傳 `False` 才以 `release_active_trade` 退回，`notify()` 拋例外時 DM 可能已入列，保留認領（寧可多算）。P1 卡第 5 項顯示 `熔斷 X/3`、情境與通道 4 保留額度。
- P1 已發過的事件不再補發觀察卡。
- **進場卡帳本**：P1 卡送達後寫一列 `push_engine_entry_cards`（`source = T1_P1`、Tier 1 第 1 段），含進場限價、**停損價、股數**、突破當下的 edge 新 Call Wall 與原突破牆；寫入失敗只記警告。Tier 1 的浮盈加碼判定讀取此列作為首批卡（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.27）；缺停損或股數的列（持倉同步自 `wall_break_t1_sent` 鏡像者）不會放行加碼。
- 每日去重鍵：P1 為 `push_live_t1_p1_{uid}_{SYM}_{YYYYMMDD}`；`FUND` 觀察卡（升級、撞上限或確認期內全閘門通過結算）為 `push_live_t1_fund_{uid}_{SYM}_{YYYYMMDD}`；其餘結算 P2 為 `push_live_t1_p2_{uid}_{SYM}_{YYYYMMDD}`（日期皆為事件日；統一納管於 `database/cache.py` 之 `push_live_` 每日清理白名單）。
- `DispatchRecord`：P1 為 `ENTRY`／`TRUE_BREAKOUT_T1_P1`／`WALL_BREAK_T1_P1`（`exposure_ratio` 取自標題的 N%／100）；P2 為 `INFO`／`TRUE_BREAKOUT_T1_P2`／`WALL_BREAK_T1_P2`。
- 推播與否只由 `/notif_settings` 控制（無環境變數開關），資料蒐集一律執行；使用者同時關閉 `push_engine_p1_entry` 與 `push_engine_p2_watch` 時同樣不認領（僅開啟其一者，對應等級才推送，另一等級在寫入前擋下且不認領）。
- **MDD 紅燈鎖定攔截**：`pipeline.py` 在進入認領前檢查 `mdd_guard_service.is_red_lockout_active(user_id)`；處於紅燈鎖定（含讀取失敗 fail-closed）時，T+1 卡片（P1 與 P2）皆不推播且不認領，避免消耗 `wall_break_t1_sent`。

---

## 4. 關鍵具名常數與物理約束

所有門檻皆為 `PRE_CALIBRATION`（尚未以前向資料校準），定義於 `nexus_core/market_analysis/wall_break.py`。

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `PENETRATION_ATR_MULT` | `0.5` | 穿越緩衝 = 0.5 × ATR15m | `nexus_core/market_analysis/wall_break.py` |
| `PENETRATION_SPOT_PCT_FALLBACK` | `0.005` ($0.5\%$) | ATR 缺失時的牆價百分比緩衝 | `nexus_core/market_analysis/wall_break.py` |
| `RVOL_PASS_MIN` | `1.5` | 相對量能通過門檻 | `nexus_core/market_analysis/wall_break.py` |
| `DAY_VOLUME_SMA_MULT` | `1.3` | 全日預估量須達日線 SMA20 量的倍數 | `nexus_core/market_analysis/wall_break.py` |
| `SKEW_BULLISH_MAX_PCT` | `50.0` | 突破方向 Skew 百分位上限 | `nexus_core/market_analysis/wall_break.py` |
| `SKEW_BEARISH_MIN_PCT` | `80.0` | 跌破方向 Skew 百分位下限，亦為突破方向 `skew` FAIL 門檻（$p > 80$；惟同時滿足 `LONG_GAMMA`＋日線 `SQZ` 擴張＋動態 `CallWall` 向上重錨定時豁免改判為 `UNKNOWN`（中性）） | `nexus_core/market_analysis/wall_break.py` |
| `GEX_HYSTERESIS_RATIO` | `1.10` | T+1 新牆 GEX 對舊牆 GEX 的遲滯倍數 | `nexus_core/market_analysis/wall_break.py` |
| `T1_STAGE1_SHARES`／`T1_FULL_SHARES` | `30`／`100` | 進場卡第一段預設股數上限與百股基準 | `nexus_core/market_analysis/wall_break_entry.py` |
| `NORMAL_STAGE1_SHARES`／`YELLOW_STAGE1_SHARES` | `30`／`15` | 體制 A 第一段原通道股數上限（正常／MDD 黃燈降檔） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `MAX_REGIME_A_SLOTS`／`YELLOW_REGIME_A_SLOTS` | `2`／`1` | Tier 1 並行槽位上限（正常 2 檔／MDD 黃燈降檔 1 檔） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| 單一個股上限、首批上限、單筆風險 | 見策略文件 11 §2.27 | 百股佔比檢核與出卡股數；BOXX 下限由配置目標決定（同文件 §2.26） | `nexus_core/market_analysis/push_engine/entry_sizing.py` |
| `T1_SIZING_TIMEOUT_SECONDS` | `15.0` | T+1 股數資料讀取逾時（秒） | `nexus_core/services/wall_break_entry_service.py` |
| `MID_PRICE_MIN`／`MID_PRICE_MAX` | `150.0`／`265.0` | P1 合規標籤「中價位效率標的（$150–$265）」判定區間 | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `T1_DAILY_P1_CAP` | `3` | 每位使用者每 ET 日 P1 上限（沿用 `DAILY_CIRCUIT_BREAKER_MAX_TRADES`） | `nexus_core/market_analysis/wall_break_entry.py` |
| `CH1_MIN_RR`／`CH1_WALL_MIN_ROOM_PCT` | `1.50`／`1.5%` | 閘門④門檻 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_ATR15_MULT`／`CH1_RISK_MIN_PCT`／`CH1_RISK_MAX_PCT` | `2.5`／`2.0%`／`8.0%` | 每股風險與停損寬度 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CONFIRMATION_WINDOW_ET` | `11:30–15:20 ET` | 資金試算與升級的確認期 | `nexus_core/market_analysis/push_engine/clock.py` |
| T+1 最早時間 | `10:00 ET` | 當日第一個不早於 10:00 且 GEX 非過期的 30 分鐘掃描 | `nexus_core/services/wall_break_service.py` |
| `T1_MAX_SESSION_GAP` | `1` | 事件日後最多 1 個 NYSE 交易日內結算，逾期標 `EXPIRED`（`T1_EXPIRED_VERDICT`） | `nexus_core/services/wall_break_service.py` |
| 逾期清掃年限 | 7 個日曆日 | 03:00 ET 維護：事件日早於此仍未結算者標 `EXPIRED` | `nexus_core/cogs/trading/scheduler.py`、`nexus_core/database/wall_break.py` |
| `wall_anchor` 保留期 | 14 日 | 03:00 ET 維護 `purge_stale_wall_break()` | `nexus_core/database/wall_break.py` |
| `wall_break_events`／`wall_break_t1_sent` 保留期 | 180 日 | 同上 | `nexus_core/database/wall_break.py` |
| `WALL_BREAK_FAST_PASS_ENABLED` | 預設 `true` | 環境變數；僅關閉 :03/:18/:33/:48 快速偵測，深度掃描偵測不受影響 | `nexus_core/config.py` |
| `_WALL_BREAK_FAST_SLOT_MINUTES` | `(3, 18, 33, 48)` | 快速偵測時槽（15m K 收盤後約 3 分鐘；偵測延遲由 10–25 分鐘降至約 3 分鐘；收盤後 16:03／半日市 13:03 另補跑一輪以涵蓋收盤棒） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py` |
| `_FAST_EVAL_MAX_AGE_SECONDS` | `2400` (40 分鐘) | 快速路徑可用的深度評估快取最大年齡 | `nexus_core/market_analysis/intraday_pipeline/pipeline.py` |
| 去重鍵前綴 | `push_live_t1_` | T+1 突破／觀察卡去重前綴（`push_live_t1_p1_`／`push_live_t1_p2_`／`push_live_t1_fund_`），已登記於每日去重清理白名單 `push_live_` | `nexus_core/database/cache.py`、`nexus_core/market_analysis/intraday_pipeline/pipeline.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 錨點與時序

- **部署首日無錨點**：`wall_anchor` 尚無前一交易日資料，當日不偵測。
- **錨點只來自新鮮 GEX**：非 `_is_stale_cache`，且至少一面牆 $> 0$ 才 upsert。
- **錨點過期**：停機或標的晚加入造成錨點不是前一個 NYSE 交易日時，不使用。
- **T+1 不在 07:00**：07:00 時 edge 尚無 GEX 桶（第一筆在 09:30），Yahoo OI 亦不保證即時更新。管線首輪在 09:30 開盤後，此時 edge GEX 多半仍是前一日的，故訂為 10:00 ET 下限；更早的掃描讓事件維持 pending。
- **提早收盤日**：全日預估量以 390 分鐘常規時段外推，未針對提早收盤日調整，屬已知限制。

### 5.2 UOA 方向信心與到期日換月

- UOA 方向由最後成交價相對 NBBO 快照推斷，數分鐘內可能翻轉。低信心成交已標為 `MIDPOINT`，因此「沒有符合條件的 UOA」判為 UNKNOWN，而非失敗。
- 兩日 GEX 到期日不同或任一日不明時，遲滯判為 UNKNOWN；ΔOI 對事件日到期日重讀，已過期則為 UNKNOWN。
- **不做牆位移徙檢核**：edge 的 CallWall 只取現價上方、PutWall 只取現價下方，所以「新牆移到舊牆之外」只要 `hold` 通過就必然成立，屬恆真式，刻意省略。

### 5.3 推播、去重與熔斷

- 只有 CLOSE_BEYOND 事件在 T+1 結算；WICK_REJECT 事件直接終局為 FAKE，沒有 T+1 列。盤中為 FAKE 的 CLOSE_BEYOND 事件仍會結算並記錄。
- 盤中 `CANDIDATE` 與 T+1 `BREAKDOWN`（跌破）不再推播 DM；唯有 T+1 `CONFIRMED` 突破（`BREAKOUT`）會以進場／觀察卡推播，其餘（`FAKE`／`UNDETERMINED`）僅分類與寫入資料庫。
- 逾期未結算（事件日後第一個 NYSE 交易日之外才輪到結算）的 CLOSE_BEYOND 事件寫入 `t1_verdict = 'EXPIRED'`，只紀錄、不推播；超過 7 個日曆日仍未被掃描結算者由 03:00 ET 逾期清掃同樣寫成 `EXPIRED`（§2.6）。日後任何校準必須排除 EXPIRED 列；`wall-break-report`（[`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.21）只在 T+1 階段排除 `EXPIRED` 與未結算列（其盤中觀測照常採用）。
- 突破方向 T+1 進場卡的去重鍵（`push_live_t1_*`）與持久去重表 `wall_break_t1_sent` 見 §3.3.6；`DispatchRecord` 紀錄為 `ENTRY`／`TRUE_BREAKOUT_T1_P1`／`WALL_BREAK_T1_P1` 與 `INFO`／`TRUE_BREAKOUT_T1_P2`／`WALL_BREAK_T1_P2`。
- 通知頻道收斂至 `push_engine_p1_entry`（P1 進場卡）與 `push_engine_p2_watch`（P2／FUND 觀察卡），由 `/notif_settings` 管控。原獨立頻道 `alpha_wall_break` 已於遷移 `v106_retire_legacy_watchlist_channels.py` 退役（歷史遷移 `v097` 仍維持凍結快照不改動）。
- 牆突破卡片沒有環境變數開關：`active_monitor.process_symbol`（牆錨點、突破／跌破事件偵測與 T+1 結算記錄）與 `_check_live_stop_touches` 一律執行，T+1 卡片是否推播只由 `/notif_settings` 的 `push_engine_p1_entry`／`push_engine_p2_watch` 控制。

### 5.4 未實作項目（如實揭露）

1. **新牆 ΔOI ≫ 0**：事件當下新牆尚未產生，且系統不保留逐履約價的 OI 歷史。
2. **真正的 OCC 結算資料**：以 Yahoo OI 代替。
3. **Call-skew 的變化量**：僅有 Skew 水位百分位，沒有變化量。

此外，牆位移徙檢核因恆真而省略（見 §5.2）。「新牆 ΔOI」與「牆位移徙」兩項的缺口，使 T+1 確認弱於來源框架的完整版本。

### 5.5 校準狀態

所有門檻皆為 `PRE_CALIBRATION`。`wall_break_events` 是供日後校準的前向蒐集紀錄（T+1 結構數值另存 `t1_metrics_json`）；在完成校準前，判讀結果不得作為已驗證的訊號，本文件亦不宣稱任何命中率。推播事後走勢以 `python -m calibration wall-break-report`（[`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.21）評估；門檻維持 `PRE_CALIBRATION`，該報告只供人工審核、不決定任何事項。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/wall_break.py`
  - 純函式：觸發偵測 `detect_wall_break_triggers`、關卡評估、Kleene 判定、T+1 結算與全部 `PRE_CALIBRATION` 常數
- `nexus_core/market_analysis/wall_break_entry.py`
  - T+1 進場卡純函式：5 道閘門、結構再核對、資金試算、P1/P2 卡片資料
- `nexus_core/services/wall_break_entry_service.py`
  - 進場卡資料接線（體制、動能、時段、總經、微觀結構、帳戶快照、MDD 等級與 Tier 1 槽位）
- `nexus_core/market_analysis/push_engine/sto_cap.py`
  - STO Call 物理封頂 DTE 三分桶（`WEEKLY_PIN_NOISE`／`INTRAWEEK_PRESSURE`／`MIDTERM_TWO_STAGE`）與兩階段 OI 驗證狀態機（`CONFIRMED_HARD_CAP`）
- `nexus_core/market_analysis/push_engine/capital_guard.py`
  - 體制 A 資金規則（段位股數上限、雙槽／單槽、單一個股上限百股檢核與中價位判定）
- `nexus_core/market_analysis/push_engine/entry_sizing.py`、`nexus_core/services/entry_sizing_service.py`
  - 出卡股數三取小、日線停損與所需日線／四巫日資料（策略文件 11 §2.27）
- `nexus_core/services/mdd_guard_service.py`、`nexus_core/market_analysis/mdd_guard.py`
  - 30D 滾動回撤守門等級查詢與紅燈封鎖（`is_red_lockout_active`）
- `nexus_core/services/account_snapshot.py`
  - NAV、BOXX 持股與報價、標的持股（缺值嚴格區分）
- `nexus_core/calibration/wall_break_report.py`
  - 推播事後走勢離線評估（唯讀，架構文件 05 §5.21）
- `nexus_core/services/wall_break_service.py`
  - `WallBreakMonitor`: 錨點 upsert、precheck、UOA 抓取、事件落庫、T+1 結算與推播編排（每個標的每輪只評估一次，結果送給所有追蹤者）
- `nexus_core/market_analysis/intraday_pipeline/pipeline.py`
  - `IntradayScanPipeline`: 對每個自選標的呼叫 `WallBreakMonitor` 攝取牆錨點與突破／跌破事件、T+1 結算與 `_check_live_stop_touches`，並將 T+1 確認突破進場／觀察卡收斂派發至 `push_engine_p1_entry`／`push_engine_p2_watch`
- `nexus_core/database/wall_break.py`
  - `wall_anchor`／`wall_break_events` 存取層與 `purge_stale_wall_break()`
- `nexus_core/database/migrations/v101_add_t1_metrics_and_opex_reeval.py`
  - `wall_break_events.t1_metrics_json` 欄位與 `wall_break_t1_sent` 表
- `nexus_core/database/migrations/v097_add_wall_break_tables.py`、`nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py`
  - `v097` 建立 `wall_anchor` 與 `wall_break_events`（歷史遷移當時回填 `alpha_wall_break`）；`v106` 退役 `alpha_wall_break` 並清理設定列
- `nexus_core/cogs/embed_builders/wall_break_embeds.py`
  - T+1 CONFIRMED 突破進場與觀察卡片 Embed（`create_wall_break_t1_entry_embed`）
- `nexus_edge_scraper/gex_scraper.py`
  - 約每 30 分鐘重算 CallWall／PutWall 的來源
- `nexus_core/market_analysis/volume_profile.py`
  - 相鄰微觀結構規格（`05_volume_profile_and_dp_poc.md`）的籌碼分佈實作
