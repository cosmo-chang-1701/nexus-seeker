# 推播引擎 v2.2 技術規格書（靜默防火牆、大盤體制路由與通道進場評估）

> 狀態：**已上線即時推播（LIVE），依 `/notif_settings` 三大推播引擎頻道控制派發，決策一律寫入日誌**。本引擎已移除僅乾跑限制與 `PUSH_ENGINE_LIVE_ENABLED`／`PUSH_ENGINE_LIVE_MINUS3X_ENABLED` 環境變數雙旗標：凡通過靜默防火牆之決策與卡片，皆經 `services/notification_dispatcher.notify()` 以 `push_live_*` 去重鍵即時派發至使用者於 `/notif_settings` 啟用之頻道（`push_engine_p0_risk`、`push_engine_p1_entry`、`push_engine_p2_watch`），且即時私訊採**送達後寫入冷卻**（`notify()` 回傳 `True` 後才呼叫 `set_cooldown()`）；決策紀錄一律寫入 `push_engine_dry_run_log` 並保留 90 天（該表每一列皆屬稽核紀錄，無 `mode` 欄）；寫入失敗不影響排程運作與即時私訊派發。**已上線實推（LIVE）之完整範圍**涵蓋：第一層靜默防火牆、第二層大盤體制路由（含體制 B 淺負／深負 `VTS <= 1.00` 減半零股額度、體制 C 分派）、第三層**Tier 1／第 0 段探針／RS 龍頭零股／通道 4 全自選掃描與雙軌併行**（`push_engine_ch1.py`：`TAIL_WINDOW_ET` 15:20–15:40 ET 評估第 0 段探針 `STAGE0`；`CONFIRMATION_WINDOW_ET` 11:30–15:20 ET 評估 Tier 1 右側或體制 B 下之 RS 龍頭零股 `RS_LEADER`，並於 `regime.allow_channel4` 評估通道 4 短線雙週期反轉共振 `CH4_DUAL_RESONANCE`；RS 龍頭零股新倉目前停用，只寫 INFO 紀錄，見 §2.12）、STO Call DTE 三分桶與兩階段 OI 驗證（08:45 ET 盤前無條件於交易日且 `is_memory_safe()` 時執行）、第四層**全追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`／`CH4`）出場規則**（尾盤確認 `NODE_POS_TAIL`、RS 龍頭零股體制 C 出場、第 0 段時間停損、開倉 $\le 5$ 交易日盤後破底與次日 `ACTION_BREAKDOWN_EXECUTE` 排程執行、通道 4 盤中保本卡（依路徑 +2.5%，基準組路徑 A +3.0%；每持倉一張、不鎖定）／體制 C 與 MDD 強平／總經尾盤平倉／T+3 時間停損）、**Tier 2 高時間框架探針**（Tier 1／RS 龍頭零股／通道 4 之後的進場卡、日線 8／21 EMA 出場與升級 Tier 1，§2.14、§2.25）、**新股輕倉事件例外**（`IpoLightEventPhase`，排在 Tier 2 之後的體制 A 確認期第三迴圈，§2.32）、BOXX 歸集、Covered Call 次交易日平倉排程（`CcCloseSchedulerCog`）、−3x 無條件清倉排程（`Minus3xLiveSchedulerCog`，由 `push_engine_p0_risk` 控制）、30D 滾動回撤守門（MDD 煞車與紅燈封鎖）及 **T+1 突破實推卡收斂**（`wall_break_entry.py` 與 `IntradayScanPipeline` 統一派發至 `push_engine_p1_entry`／`push_engine_p2_watch`，去重鍵 `push_live_t1_*`）。
>
> 本版涵蓋已合併的部分：第一層（靜默防火牆，含 MDD 紅燈鎖定、送達後寫入冷卻與通道 4 總經 Tier-1 48h→8h 縮窗豁免及可執行尾盤平倉）、第二層（Regime A／B 淺負深負／C 路由器與通道 4 強平判定）、附錄 A（狀態表，含 v103 `push_engine_sto_caps` 與 `push_engine_ch4_meta`）、附錄 B（排程時刻對照，含 08:45 ET 盤前 STO OI 驗證）、第三層的共通否決積木、體制 A／B 資金守門與跨通道權益預算（`capital_guard.py`）、STO 物理封頂三桶與兩階段狀態機（`sto_cap.py`）、Tier 1 動態評分（`ch1_scoring.py`）、CC 開倉篩選與平倉排程（`cc_contract_screen.py`、`cc_close_schedule.py`）、Tier 1／第 0 段探針／RS 龍頭零股／通道 4 的進場評估器、第四層（出場、避險、備兌買權與 BOXX 歸集的純規則，含 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 出場規則）與第五層（P0／P1／P2／排程卡片內容與 Embed 版面），皆為純函式或純資料。另有執行層（§3.8、§3.9）於背景排程呼叫這些規則並派發即時私訊；**仍待後續階段補齊之項目**：Tier 1 UOA 掃單階梯／CallWall 向上重錨定／段位持倉均價來源，以及需要 `systemic_no_basis_divergence` 之體制 C 核心 −3x 對沖分支（見 §5.4、§5.5）。
>
> 部分風控與倉位參數另有「基準／擴張」雙模式（§2.24，使用者設定預設自動切換）；本文未特別註明的數值皆為基準組。
>
> v1.20.9 補強：持倉同步與進場卡帳本（§3.8.1）、多頭停損觸價 P0 卡（§2.14）、卡片標題模式標籤（§2.24）、第 0 段探針殺幅 1.2×ATR1D 與 8.0% 停損寬度上限（§2.11）、通道 4 財報隔離 0–3 日／路徑 A 放寬／路徑依賴的保本觸發／路徑 C（§2.23）、CC 賣出卡接線（§2.15）、STO 與翻多前哨 P2 卡（§3.5、§3.9），以及卡片文字的 UTC+8 加註；**所有輪詢、靜默防火牆、通道與 09:55／10:00 ET 等時間窗均未更動**。

## 1. 核心哲學與適用市場環境

### 1.1 設計目標

推播引擎的目標是把「何時可以推、推什麼」拆成五層，每一層只回答一個問題（前三層為判定，第四、五層為出場規則與卡片內容；程式碼 docstring 對第四、五層的層級稱呼略有不同，例如出場模組自稱第三層、卡片模組自稱第四層，一律以本文的編號為準）：

1. **第一層：靜默防火牆**（`silence_gate.py`、`clock.py`）。現在這個時刻、這一天的狀態，允不允許發出一則新倉訊息？
2. **第二層：體制路由器**（`router.py`）。大盤在 Gamma Flip 之上還是之下？哪些通道（Channel）此刻可以開？
3. **第三層：通道與共通否決**（`common.py` 為共用積木；`sto_cap.py` 為 STO 物理封頂 DTE 三分桶與兩階段 OI 驗證；`channel1_right_side.py`、`channel2_stage0.py`、`channel3_rs_leader.py`、`channel4_catalyst_rebound.py` 為 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 的進場評估器）。評估器只回答「此刻此標的符不符合進場條件、建議幾股、停損在哪」。
4. **第四層：出場、避險、備兌買權與 BOXX 歸集**（`exits_positions.py`、`exits_hedge_cc.py`）。已持有的部位此刻要不要動、動哪一種、緊急程度為何（P0／P1）？
5. **第五層：卡片內容**（`card_payload.py`；Discord 版面在 `cogs/embed_builders/push_engine_embeds.py`）。決策要以什麼欄位與文字呈現，頁尾一律為 UTC+8 時間？

前四層與卡片內容組裝都是**純函式**：不做 I/O、不讀資料庫、不連網、不呼叫 `now()`；時間與狀態一律由呼叫端傳入（Embed 版面僅依卡片資料產生 `NexusEmbed`，不發送）。這讓每一條規則都可以用固定輸入逐項單元測試，也讓乾跑日誌能完整重現當時的判定。

### 1.2 適用市場環境

- 只針對美股常規交易時段（America/New_York，以下稱 ET）。非交易日、半日市、開盤價差期、首輪例行限價執行期與動能斷層期一律不發新倉訊息（唯一例外：`LONG_CALL` 通道的 P1 新倉在 10:45–11:15 ET 可通過動能斷層期，§2.31）。
- 大盤以 SPY 作為 SPX 的代理（見 §5.1 的命名假設），以 Gamma Flip 為體制分界：
  - **Regime A**：開放 Tier 1；若 $\text{VTS} \le 1.00$ 且 MDD 未觸及警戒，同步開放通道 4 全額零股。即時路由以緩衝 ≥ 0% 判 A、< 0% 判 B，推播引擎再套上收盤體制狀態（A↔B 非對稱遲滯，§2.4），盤中只能比收盤狀態更保守。
  - **Regime B**：現貨在 Flip 之下但未達深層破位（即時路由判 B），或現貨已回到 Flip 之上但收盤狀態尚不允許回到 A（`B_HOLD`，§2.4.1）。即時路由判 B 時開放第 0 段探針與 RS 龍頭零股（新倉停用，§2.12），僅允許 −1x 避險；`B_HOLD` 不開放第 0 段探針、RS 龍頭零股與 −1x。即時路由另區分為**淺負區域**（`SHALLOW`：$-1.0\% \le \text{緩衝} < 0\%$，於 $\text{VTS} \le 1.00$ 且 MDD 健康時開放通道 4 全額零股）與**深負區域**（`DEEP`：$\text{緩衝} < -1.0\%$ 且未達 C 三重硬鎖，於 $\text{VTS} \le 1.00$ 且 MDD 健康時開放通道 4 **減半零股額度** `ch4_reduced_sizing = True`，名目 $\le 4.0\%$ NAV、單筆風險 $\le 0.20\%$ NAV；若 $\text{VTS} > 1.00$ 期限結構倒掛則封鎖通道 4 新倉，既有通道 4 部位免強平）。
  - **Regime C**：深層破位三重硬鎖成立，封鎖所有新倉通道（Tier 1／第 0 段探針／RS 龍頭零股／通道 4），不建議任何 `-3x` 反向 ETF，並觸發既有通道 4 部位立即 P0 清倉轉泊 BOXX（30 日滾動 MDD $\le -6.5\%$ 或 MDD 黃／紅燈時亦同）。
  - **UNKNOWN**：輸入不足以判定時，所有通道旗標皆為 `False`（fail-closed）。

### 1.3 與既有規格的關係

本引擎不修改任何既有閘門。它沿用既有常數（深層破位門檻、財報隔離天數、−1x 避險比例區間），不重複寫死數字；差異與並存關係見 §5.3 的「與既有規格之差異對照」。相關既有規格：[`01_regime_routing_matrix.md`](01_regime_routing_matrix.md)、[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md)。

## 2. 數學模型與量化推導

### 2.1 SPX 緩衝

令 $S$ 為現貨（SPY 代理），$F$ 為 Gamma Flip，緩衝以百分比表示：

$$
\text{buffer} = \frac{S - F}{F} \times 100\%
$$

實作上取既有函式 `compute_gamma_flip_breach_pct`（跌破幅度，正值代表現貨在 Flip 之下）的負值：$\text{buffer} = -\text{breach}$。現貨或 Flip 缺失、非有限或非正時回傳 `None`，體制為 UNKNOWN。

### 2.2 Regime C 深層破位三重硬鎖

令 $\varepsilon = 10^{-9}$。三個條件**同時**成立才是 Regime C：

$$
\text{RegimeC} \iff \big(\text{buffer} < -1.0\%\big) \;\wedge\; \big(\text{VIX} \ge 22.0\big) \;\wedge\; \big(\text{VTS} > 1.00\big)
$$

判定委託既有函式 `is_deep_breakdown_triple_lock`：破位幅度為嚴格大於 $1.0\% + \varepsilon$、VIX 為 $\ge 22.0 - \varepsilon$、VTS 為嚴格大於 $1.00 + \varepsilon$。三者任一缺失（非有限值）不成立。

### 2.3 Regime A 與 unlock_full_cc

$$
\text{RegimeA} \iff \text{buffer} \ge 0\%
$$

$$
\text{unlock\_full\_cc} \iff \big(\text{buffer} > 1.5\% + \varepsilon\big) \;\wedge\; \big(\text{cc\_open\_blocked} = \text{False}\big)
$$

`unlock_full_cc` 只在 Regime A 內才可能為真；`cc_open_blocked` 為 `None`（未知）視同被擋，不解鎖。解鎖條件為**嚴格大於** 1.5%，剛好等於 1.5% 不解鎖。

以上為即時路由的判定；推播引擎的生效體制另經收盤遲滯狀態套用（§2.4.1）。

### 2.4 Regime B（淺負／深負分區）、−1x 避險區間與通道 4 路由／強平

不屬於 C 也不屬於 A 的情況（$-1.0\% \le \text{buffer} < 0\%$，或深層破位但 VIX／VTS 已知且未達三重硬鎖）一律為 B。B 回傳的 −1x（PSQ／SH）建議比例區間取自既有常數 `TIER1_PSQ_MIN_PCT`～`TIER1_PSQ_MAX_PCT`，即 $[10\%, 30\%]$。

`route_regime(..., rolling_30d_mdd=None, mdd_level=None)` 另依緩衝、VTS 期限結構與 30D MDD 計算通道 4 旗標 `allow_channel4`、`regime_b_zone`（`SHALLOW`｜`DEEP`）與減半倉位旗標 `ch4_reduced_sizing`：

$$
\text{MDDBlocksCh4} \iff \big(\text{mdd\_level} \in \{\text{YELLOW\_COOLDOWN},\ \text{RED\_LOCKOUT}\}\big) \;\vee\; \big(\text{rolling\_30d\_mdd} \le -6.5\% + \varepsilon\big)
$$

$$
\text{VTSBlocksCh4} \iff \big(\text{vts\_ratio 未知}\big) \;\vee\; \big(\text{vts\_ratio} > 1.00 + \varepsilon\big)
$$

$$
\text{RegimeBZone} = \begin{cases} \text{SHALLOW}, & -1.0\% - \varepsilon \le \text{buffer} < 0\% \\ \text{DEEP}, & \text{buffer} < -1.0\% - \varepsilon \end{cases}
$$

- **通道 4 僅於以下三種情況關閉新倉**：（1）`Regime C`；（2）`MDDBlocksCh4`（MDD 警戒或黃／紅燈）；或（3）`VTSBlocksCh4`（`VTS > 1.00` 期限結構倒掛，或 VTS 未知／非有限值，`_vts_blocks_ch4`；未知時原因為「VTS 未知，封鎖通道 4 新倉（fail-closed）」，只封鎖新倉、不觸發既有部位強平）。
- **體制 A**：`allow_channel4 = (not MDDBlocksCh4) and (not VTSBlocksCh4)`，`ch4_reduced_sizing = False`（`regime_b_zone = None`）。
- **體制 B 淺負（`SHALLOW`）**：`allow_channel4 = (not MDDBlocksCh4) and (not VTSBlocksCh4)`，`ch4_reduced_sizing = False`，開放通道 4 全額零股新倉。
- **體制 B 深負（`DEEP`）**：因尚未達體制 C，前方已保證 `vts_ratio` 與 `vix` 已知；若 `VTS <= 1.00` 且 MDD 健康，則 `allow_channel4 = True` 且 **`ch4_reduced_sizing = True`**，開放減半零股額度（`CH4_DEEP_B_MAX_NOMINAL_PCT = 4.0` % NAV、`CH4_DEEP_B_MAX_LOSS_PCT_NAV = 0.20` % NAV）；若 `VTS > 1.00`（期限結構倒掛）且 MDD 健康，則 `allow_channel4 = False` 僅封鎖新倉，**既有通道 4 部位免於強平**；若觸及 MDD 警戒或黃／紅燈（`MDDBlocksCh4`），則除 `allow_channel4 = False` 封鎖新倉外，另觸發既有通道 4 部位立即 P0 強制清倉。
- **體制 C 或 MDD 觸及警戒**：`is_channel4_force_liquidate` 於 $\text{Regime} = \text{C} \;\vee\; \text{MDDBlocksCh4}$ 時回傳強平為真（執行期讀 `guard_profile.mdd_yellow_dd`。常數 `CH4_MDD_CLOSE_THRESHOLD = -0.065`（引用 `MDD_YELLOW_DD`）與 `CH4_MDD_RED_THRESHOLD = -0.090`（引用 `MDD_RED_DD`）兩者都沒有正式環境讀取端，僅保留為測試釘住的基準值；通道 4 不另以紅燈線判定），要求既有通道 4 部位立即 P0 清倉轉泊 BOXX（單純 `VTS > 1.00` 或深負 B 不強平既有倉）。

### 2.4.1 跨面板緩衝與收盤體制遲滯（`spx_flip_buffer.py`、`regime_hysteresis.py`、`regime_overlay.py`）

**跨面板緩衝**：即時緩衝取自多個面板（即時報價、期權鏈估算、GEX 快照、總經面板）。與最新快照同一時間戳者以該快照為準，否則取各有效面板的**最小值**；最大與最小相差超過 $0.05$ 個百分點（`BUFFER_MISMATCH_TOLERANCE_PCT`）時，卡片與日誌附「⚠️ 各面板 GEX Flip 緩衝不一致（面板 +x%／…），已採最小值 +x%」。只有經 `live_buffer()` 取值的呼叫端（`/x` 與批次雷達共用的大盤體制、推播引擎盤中路由）對只有期權鏈估算且沒有現貨時間戳的情況判 UNKNOWN；T+1 卡、核心輪動的即時市場輸入、以及 Tier 1 掃描在該 tick 尚無體制判定時的備援路由直接取上述解析值，不套此限制。

**收盤緩衝**：每日收盤觀測寫入 `regime_close_daily`（含當日生效 HY 層級 `hy_oas_tier`，遷移 v126；從未有 FRED 觀測時存 NULL）。收盤觀測捨棄現貨時間戳早於收盤超過 300 秒的面板，以及沒有現貨時間戳的期權鏈估算；其他沒有現貨時間戳的面板保留。

**收盤狀態機**（`replay_regime_state`，由收盤紀錄重播，不另行持久化；單日微破容忍下限 -0.35%，體制 B 回到 A 的收盤門檻 +0.50%）。令 $b$ 為收盤緩衝：

| 前一狀態 | 條件 | 新狀態（phase） |
| :--- | :--- | :--- |
| 任一 | 當日體制 C（收盤或盤中） | C |
| 任一 | $b \ge +0.50\%$ | A（`A`） |
| A | $0\% \le b < +0.50\%$ | A 縮半區（`A_HALF`） |
| 非 A | $0\% \le b < +0.50\%$ | B（`B_HOLD`，緩衝未達 +0.50%） |
| A | $-0.35\% \le b < 0\%$、為第 1 個收在 Flip 下方的收盤、VTS $\le 1.00$、HY OAS 🟢 | A 遲滯警戒態（`AB_ALERT`） |
| A | 其餘 $b < 0\%$ | B（`B`） |
| 非 A | $b < 0\%$ | B（`B`） |

VTS 或 HY 層級缺值時不得停在警戒態。緩衝缺值或體制 UNKNOWN 的收盤列不改變狀態、也不重置跌破天數。狀態分 `FRESH`（最新應有資料日已知，或當日盤中 C）、`STALE`、`EMPTY`、`UNREADABLE`。

**盤中套用**（`apply_live_regime_state`，每個 tick 一次；盤中只能更保守）：

| 收盤狀態 | 盤中路由 | 生效結果 |
| :--- | :--- | :--- |
| 任一 | C | C；盤中 UNKNOWN 不變 |
| 任一 | B（非 FRESH 體制 A） | 體制 B，啟用跨層門檻（§2.25） |
| FRESH 體制 A | A | 收盤為 `AB_ALERT` 時維持警戒態至下一次收盤；否則緩衝 ≥ +0.50% 為 `A`，不足為 `A_HALF` |
| FRESH 體制 A | B，且 $-0.35\% \le b < 0\%$、VTS $\le 1.00$、HY OAS 🟢 | `AB_ALERT` |
| FRESH 體制 A | 其餘 B | `B_PENDING`（體制 B，待收盤確認） |
| FRESH 體制 B／C | A | `B_HOLD` |
| `UNREADABLE` | A | `B_HOLD` |
| `EMPTY` | A | 緩衝 ≥ +0.50% 才為 A，否則 `B_HOLD` |
| `STALE` | A | 收盤體制 A 且緩衝 ≥ +0.50% 才為 A（不解鎖積極），否則 `B_HOLD` |

- **遲滯警戒態**（`AB_ALERT`）：體制仍為 A，停開新 Tier 1（含 RS 龍頭零股）與浮盈加碼，不解鎖積極多頭與反向 ETF，啟用跨層門檻（§2.25），Long Call 改半額；**通道 4 照常**，衛星權益上限沿用體制 A。第 0 段探針旗標沿用盤中路由：警戒態源自盤中單日微破（盤中路由為 B）時維持開放（仍受 §2.11 紅線限制），盤中路由為 A 時不開放。
- **`B_HOLD` 的旗標**：體制記為 B（`SHALLOW`），停開 Tier 1、第 0 段探針、RS 龍頭零股與 −1x／反向 ETF，不解鎖完整 CC 與積極權益；通道 4 沿用盤中路由結果不變，並啟用跨層門檻（§2.25）。
- **`B_HOLD` 的出場例外**：收盤狀態不是 FRESH 的非 A（無紀錄、過期、讀取失敗）時，單憑 `B_HOLD` 不觸發 +2x ETF 退出卡（其他出場條件照常）。

### 2.5 UNKNOWN 的 fail-closed 條件

若 $\text{buffer} < -1.0\% - \varepsilon$ 但 VIX 或 VTS 未知，無法排除 Regime C，**不得誤判為 B**，回傳 UNKNOWN。

### 2.6 總經黑窗與通道 4 48h→8h 縮窗豁免／尾盤強平

令事件時間為 $T$（UTC）。常規靜默防火牆（`active_macro_blackout`）的 Tier-1 與 Tier-2 黑窗為半開區間：

$$
\text{Blackout}_1 = [\,T - 8\,\text{h},\; T + 30\,\text{min}\,), \qquad \text{Blackout}_2 = [\,T - 4\,\text{h},\; T + 30\,\text{min}\,)
$$

總經日曆未知（`calendar_known = False`）時 fail-closed，視為黑窗。

**通道 4 Tier-1 總經 48h→8h 縮窗豁免（`evaluate_ch4_macro_blackout`）**：通道 4 除遵守 Tier-2 $[-4\text{h}, +30\text{m})$ 與 Tier-1 核心 $[-8\text{h}, +30\text{m})$ 絕對封鎖外，在 Tier-1 延伸視窗 $[T - 48\,\text{h},\; T - 8\,\text{h})$（`MACRO_TIER1_EXTENDED_PRE_HOURS = 48.0`）內，須**同時通過四項豁免檢核**（`Ch4MacroExemptionInputs`，任一缺失或非有限即 fail-closed 封鎖）：

$$
\text{Ch4Exempt} \iff \big(h_{\text{earn}} > 72\,\text{h}\big) \;\wedge\; \big(\text{RVOL}_{15m} \ge 1.2\big) \;\wedge\; \big(\text{ADV}_{\$} > \$500\text{M}\big) \;\wedge\; \big(\text{MDD}_{30d} > -2.5\%\big)
$$

對應具名常數：`CH4_EXEMPT_MIN_EARNINGS_HOURS = 72.0`、`CH4_EXEMPT_MIN_RVOL_15M = 1.2`、`CH4_EXEMPT_MIN_ADV_DOLLAR = 500_000_000.0`、`CH4_EXEMPT_MIN_ROLLING_30D_MDD = -0.025`（各含容差 $\varepsilon = 10^{-9}$）。通過豁免後，若該 Tier-1 事件落於下一正規交易日開盤前或開盤後 8 小時（`CH4_MACRO_NEXT_OPEN_WINDOW_HOURS = 8.0`）內，`last_regular_session_before` 會錨定事件前最後一個正規尾盤確認視窗（15:20–15:40 ET，冬令 04:20–04:40／夏令 03:20–03:40 UTC+8）作為 `tail_flatten_deadline_utc8`。

**可執行總經前夕尾盤平倉判定（`evaluate_ch4_macro_overnight_flatten`）**：僅於**NYSE 交易日尾盤確認視窗** $[C - 40\,\text{min},\; C - 20\,\text{min})$（常規日 `15:20–15:40 ET`，冬令 `04:20–04:40`／夏令 `03:20–03:40 UTC+8`；半日市 13:00 收盤為 `12:20–12:40 ET`）觸發；非交易日或盤外時段（例如 `13:30 UTC+8`）一律回傳不動作。若下一正規交易日開盤 $O_{\text{next}}$ 後 $8$ 小時內（$(t_{\text{now}},\, O_{\text{next}} + 8\,\text{h}]$）有美股 Tier-1 總經事件，且目前停損未鎖定保本（$\text{Stop} < \text{Entry} \times 1.002 - \varepsilon$），立即觸發 `CH4_MACRO_FLATTEN`（P0 平倉）；已鎖定保本停損者可抱單過事件。

**低風險保留例外（`CH4_MACRO_KEEP`）**：上述觸發條件成立時，若同時滿足下式，則不發 P0 平倉，改回傳保留通知（`should_act = False`，`priority = NONE`），原 `STOP MARKET` 維持不動：

$$
\text{Keep} \iff \text{MDD}_{30d} > -2.0\% \;\wedge\; \frac{q \times S \times 15\%}{\text{NAV}} < 0.50\%
$$

其中 $\text{MDD}_{30d}$ 為小數（`view.last_dd`，例 $-0.02$ 即 $-2.0\%$；具名常數 `CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD = -0.02`），名目以**現價** $S$ 計（$q \times S$），跳空損失比例由 `gap_shock_loss_pct_of_nav` 計得（`CH4_GAP_SHOCK_PCT = 15.0`），上限 `CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV = 0.5`（% NAV）；兩條件皆為嚴格不等式（含容差 $\varepsilon = 10^{-9}$）。MDD、NAV、部位名目或停損價任一缺值或無效即例外不成立，fail-closed 維持 P0 平倉。保留時輸出動作 `CH4_ACTION_MACRO_KEEP`（`CH4_MACRO_KEEP`；乾跑 INFO 列載明 MDD 與跳空損失百分比、保留原 STOP MARKET；該 INFO 列每使用者／標的／交易日僅一筆）。

HY OAS 讀取失敗期間，今日已保留過的持倉不會改出清倉卡，尾盤節點於視窗內重試；每次因此壓下清倉卡都記一行 warning（僅使用者 ID 與代號）。

### 2.7 冷卻階級與到期

階級（rank）由優先級與階段組成，$\text{order}(P2)=1,\ \text{order}(P1)=2,\ \text{order}(P0)=3$：

$$
\text{rank} = 10 \cdot \text{order}(\text{priority}) + \text{stage}, \qquad \text{stage} \in \{0, 1, 2, \dots\}\ (\text{缺值視為 } 0)
$$

冷卻到期時間為 $t_{\text{until}} = t_{\text{now}} + 60\,\text{min}$。新請求被冷卻擋下的條件：

$$
t_{\text{now}} < t_{\text{until}} \;\wedge\; \text{rank}_{\text{new}} \le \text{rank}_{\text{cooldown}}
$$

只有階級嚴格高於既有冷卻者（升級）才能在冷卻期內放行並覆寫冷卻。

### 2.8 尾盤核心與盤後掃描時刻

令收盤時間為 $C$（常規日 16:00 ET，半日市為實際收盤時間）：

$$
t_{\text{tail core}} = C - 30\,\text{min}, \qquad t_{\text{post scan}} = C + 15\,\text{min}
$$

常規日分別為 15:30 與 16:15。收盤時間未知時以 16:00 計。

### 2.9 第三層共通否決（積木）

共通否決在 `common.py`，四個通道（`CH1`、`STAGE0`、`RS_LEADER`、`CH4`）共用，皆為純函式：

- 財報隔離：財報日與 ET 今日相差 $0 \sim 2$ 個日曆日（≈ 48 小時）否決；**僅通道 4** 放寬為 $0 \sim 3$ 個美東日曆日（`CH4_EARNINGS_LOCK_DAYS = 3`，≈ 72 小時）；Tier 1／第 0 段探針／RS 龍頭零股維持 0–2 日。財報日未知放行並附「財報日未知」備註；已過去的財報日不影響。
- 資料新鮮度：使用快取資料、GEX 資料年齡未知、GEX 年齡超過 30 分鐘、15 分 K 微觀資料不可用，皆否決。
- Max Pain 正乖離／偏離：
  - 到期日：進場快照取 `select_dte5_expiries` 的第一個到期日（DTE ≥ 5，上限 45 天），不取本週五（週一至週四僅剩 DTE 1–4）。沒有合格到期日、或該到期日算不出痛點時視為缺失並否決，不退回更近的到期日。選定到期日超過 30 天時，`get_unified_max_pain` 不計算痛點，同樣否決（見 [`../valuation_pricing/02_expected_move_and_max_pain.md`](../valuation_pricing/02_expected_move_and_max_pain.md) §5.8）。
  - `CH1`／`STAGE0`／`CH4` 採**現價為分母**之偏離 `max_pain_deviation_from_price_pct` $= (S - \text{MP}) / S \times 100\%$。`CH1` 與 `STAGE0` 上限為 `15.0%`。
  - `CH4` 路徑 A／B 上限由 `ch4_max_pain_limit_pct(S, L_{20})` 決定：$S \le L_{20} \times 1.12$（`CH4_MAX_PAIN_NEAR_LOW_MULT`）時為 **`22.0%`**（`CH4_MAX_PAIN_NEAR_LOW_DEVIATION_PCT`），其餘為 **`18.0%`**（`CH4_MAX_PAIN_MAX_DEVIATION_PCT`）。$L_{20}$ 為交易日之前 20 個已收盤交易日的最低價（`low_20d_from_daily_df`，取自既有日線快取，只為通道 4 候選讀取）；不足 20 根、含無效值、最新一根距今超過 7 天或讀取失敗時固定 `18.0%`。路徑 C 的上限見 §2.23。
  - `RS_LEADER` 採 Max Pain 為分母之正乖離 `max_pain_premium_pct` $= (S - \text{MP}) / \text{MP} \times 100\%$，上限為 `25.0%`。
  - Max Pain 缺失或降級也否決。
  - 本次套用的上限寫在 `VetoResult.max_pain_limit_pct`，Tier 1／第 0 段探針／通道 4 的評估結果以 `EntryEvaluation.max_pain_limit_pct` 帶到進場卡；卡片的 PASS／FAIL 與閘門用同一個上限。
- 資料有效性：現價非有限值（`CH1`／`STAGE0`／`CH4` 另含現價 $\le 0$）時否決（「現價無效」）；Max Pain 降級與 Max Pain 缺失是兩條獨立原因，且依序只回報其一（降級優先）。

通道本體的進場評估見 §2.10～§2.12 與 §2.23。原因的累積方式各通道不同：Tier 1 累積全部原因；第 0 段探針在資料否決（價格、NAV、ATR 或持倉佔比無效）時立即回傳，否則累積；RS 龍頭零股遇到第一個失敗即回傳（共通否決的多條原因一次回傳；見 §3.5）；通道 4 在前置封鎖（體制／MDD／已持倉／總經黑窗）通過後累積所有鎖與共通否決原因。

#### 2.9.1 進場與 CC 的牆位基準（DTE ≥ 5 CallWall）

edge 的 CallWall 實際上只涵蓋最近一檔到期日（見 [`../microstructure/01_gex_topology_and_walls.md`](../microstructure/01_gex_topology_and_walls.md) §5），不適合當數日持有的目標牆。推播引擎改用 core 自算的 DTE ≥ 5 CallWall（`services/dte5_wall_service.py::load_entry_call_wall`：DTE 5–45 前 4 個到期日、履約價 $\ge$ 參考價、Call GEX 最大者）。

| 用途 | 牆位 |
| :--- | :--- |
| Tier 1、通道 4 路徑 A／B／C、T+1 進場卡的空間、有效天花板、R/R 與回踩目標 | DTE ≥ 5 |
| CC 賣出的距牆條件與合約挑選 | DTE ≥ 5 |
| 通道 4 保本鎖的第一道 CallWall | 現行牆位與 DTE ≥ 5（以進場價為參考價）兩者取近（§2.23 第 4 點） |
| 突破偵測：`wall_break_events`、`prev_call_wall`、`original_call_wall`／`new_call_wall` 的段位條件與偽突破鎖、慢牛豁免的牆位上移、即期釘住一致性檢核、T+1 結構再核對 | edge（不變） |

- **惰性載入**：只有牆位以外的閘門全部通過（或僅剩牆位幾何類否決）的標的才載入期權鏈（`ch1_needs_room_wall`、`ch4_needs_room_wall`、`ch4_path_c_needs_room_wall`、`t1_needs_room_wall` 以極遠牆試算）。未載入的列以近月牆記錄（Tier 1）或不帶牆位（通道 4、T+1），兩者都不會因此出進場卡。
- **缺值與紙牆（fail-closed）**：載入失敗、逾時、鏈過期或品質不足、20 日平均成交額取不到，視為缺值；牆的 Call GEX 低於 `thin_wall_threshold(ADV)` 視為紙牆。進場與 CC 賣出一律不出卡並記錄缺口原因，**不退回近月牆或進場時牆位**；T+1 只發 P2 觀察卡並列出缺口。`load_dte5_call_wall` 的 `wall_gex` 以每 1% 價格變動計，比較前除以 0.01 還原為薄牆門檻的原始尺度（`is_dte5_wall_effective()`，§2.28／§2.29 的紙牆檢核共用）。
- **快取與時限**：同一（標的、交易日）快取 240 秒（`ENTRY_WALL_CACHE_TTL_SECONDS`）；牆位僅在現價不高於牆且較載入時下跌不超過 0.5% 時沿用，缺值／紙牆結果只沿用於相近的參考價。單一標的載入時限 20 秒（`ENTRY_WALL_LOAD_TIMEOUT_SECONDS`）。每次實際載入記錄累計的成功／缺值／紙牆次數。
- **卡片**：進場卡第四項、CC 賣出卡第六項附「DTE≥5 CallWall $X（彙總到期日 …）」，Tier 1 進場卡第六項的近月牆改標「近月新頂牆」；Tier 1 P2 卡加一行目標牆基準。
- **已知限制**：`/x` 仍顯示近月牆；Tier 1 排序分數、影子評估、OpEx 重估與停用中的 RS 龍頭零股仍用近月牆；Tier 1 進場卡帳本的 `call_wall_at_entry` 照舊記近月牆（通道 4 的 `breakout_wall` 則記 DTE ≥ 5 天花板）。

### 2.10 Tier 1：右側三段式建倉（僅 Regime A）

本節與 §2.11、§2.12、§2.23 的股數與停損是進場卡的**原通道值（上限）**；出卡股數與最終停損見 §2.27。

段位由持有段位 `held_stage` 決定：`None`／0 → 第一段、1 → 第二段、2 → 第三段；其他值（已滿倉的 3、負數等）視為段位無效，回傳 `BLOCKED`。三段目標股數為 `CH1_STAGE_SHARES = {1: 30, 2: 40, 3: 30}`，合計 `CH1_FULL_SHARES = 100`（Q19：以 100 股為整手單位；`CH1_FULL_SHARES` 僅是三段之和的記錄，評估邏輯不直接引用）。`held_stage = 0`（第 0 段試單部位）進第一段時，目標股數為補齊至 30 股的差額。

令 $S$ 為現價，$W$ 為目標牆（三段皆為 DTE ≥ 5 CallWall，§2.9.1；`call_wall`／`new_call_wall` 仍須有值，供偽突破鎖與段位條件判定），$C_{\text{STO}}$ 為確認 STO 硬封頂價（僅採計 `sto_cap_records` 中的 `CONFIRMED_HARD_CAP` 與顯式 `sto_cap_price`，暫定警示與短週期僅作備註；見 §2.22），目標價 $P^{*}$ 取兩者較小值（只有 $W$ 有效時才計算）：

$$
P^{*} = \min(W,\ C_{\text{STO}}), \qquad \text{Reward} = P^{*} - S, \qquad \text{room} = \frac{\text{Reward}}{S} \times 100\%
$$

風險取三者最大值，並以 8% 為上限；停損為現價減風險：

$$
\text{Risk} = \max\big(2.5 \times \text{ATR}_{15m},\ 2.0\% \times S,\ S - L_{\text{inv}}\big), \qquad \text{Risk} \le 8.0\% \times S + \varepsilon, \qquad \text{Stop} = S - \text{Risk}
$$

其中 $L_{\text{inv}}$ 為結構失效線（`entry_geometry.ch1_structure_invalidation`）：優先取現價下方距離 < 2.0% 的最高正 GEX 履約價 $K - 0.5 \times \text{ATR}_{15m}$；僅當該線不存在、且 PutWall 為**負 GEX 節點並位於現價下方超過 3.0%** 時，才退用 $L_{\text{inv}} = \text{PutWall} - 0.25 \times \text{ATR}_{1D}$（日線 ATR(14)）。備援僅適用 Tier 1；ATR15 缺失時不得啟用備援，ATR1D 缺失、PutWall 距離 ≤ 3.0% 或非負 GEX 時一律視為無失效線。結構失效線或 ATR15 缺失（或 ATR15 ≤ 0）時直接否決、不計算風險（fail-closed）。報酬風險比：

$$
\text{R/R} = \frac{\text{Reward}}{\text{Risk}}
$$

第一段 R/R 門檻為 $\ge 1.50 - \varepsilon$（Q2：計畫預設值）；`strict_mode = True` 時改為 $\ge 2.20 - \varepsilon$。非嚴格模式下仍會在備註記錄「嚴格模式（R/R ≥ 2.20）通過／未通過」。第二段 R/R 固定要求 $\ge 2.20 - \varepsilon$；第三段不檢查 R/R。第一段動能（Q6）：W、3D、D、65m 須皆 $> 0$（不接受 $D = 0$；D 顏色為 Golden 時僅附備註）。全三段（第一、二、三段）皆須滿足現價 $>$ 個股 Gamma Flip（且 Flip $> 0$）；`session_vwap` 缺失、非有限值或 $\le 0$ 一律否決，且須 $S \ge \text{session\_vwap} - \varepsilon$；`momentum.m15` 若有提供須 $> 0$，`has_heavy_put_bto = True` 即否決；第三段覆寫為合併停損 `merged_stop_price` 後，同樣受 $S - \text{Stop}_{\text{merged}} \le 8.0\% \times S + \varepsilon$ 風險上限約束。`_resolve_sto_cap` 僅採計 `sto_cap_price > 0`（忽略非正數），且非硬封頂提示紀錄過濾為 `strike > spot`。

加碼鎖（皆含 $\varepsilon = 10^{-9}$ 容差）：

$$
\text{1→2 鎖：}\ S \ge \bar{P}_1 \times 1.01 - \varepsilon\ \ \vee\ \ S \ge \bar{P}_1 + 0.5 \times \text{ATR}_{15m} - \varepsilon
$$

$$
\text{2→3 鎖：}\ S > \bar{P}_{\text{total}}\ \ \wedge\ \ \text{Stop}_{\text{merged}} \ge \bar{P}_{\text{total}} - \varepsilon, \qquad S < W_{\text{new}} \times (1 - 0.5\%)
$$

$\bar{P}_1$ 為第一段均價，$\bar{P}_{\text{total}}$ 為總均價，$\text{Stop}_{\text{merged}}$ 為合併後新停損。$W_{\text{new}}$ 為 edge 的 `new_call_wall`；第三段的 0.5% 牆緩衝（Q18）與以 DTE ≥ 5 牆計算的 1.5% 牆距鎖是兩道獨立條件。

第二、三段在執行期只對引擎部位出卡，放行條件、輸入接法與送卡前核對見 §2.27「浮盈加碼卡」。第二段只在現價**高於**已突破的原牆時出卡：現價等於或低於原牆一律不出卡，回踩路徑不適用於第二段（送卡前擋下）。

#### 2.10.1 體制 A 槽位、資金規則與 MDD 黃燈降檔（`capital_guard.py`）

體制 A 建倉前由 `ch1_limits` 與 `evaluate_regime_a_capital` 強制檢核（乾跑 Tier 1 與實推 T+1 進場卡共用；缺任一值一律 fail-closed 阻擋）：

1. **MDD 狀態連動（黃燈降檔與紅燈封鎖）**：
   - `NORMAL`：第一段股數上限 `NORMAL_STAGE1_SHARES` = **30 股**（一手 100 股中的 30 股；出卡股數見 §2.27）、Tier 1 並行槽位上限 `MAX_REGIME_A_SLOTS` = **2 檔**。
   - `YELLOW_COOLDOWN`：第一段降為 `YELLOW_STAGE1_SHARES` = **15 股**（慢牛豁免第一段同為 15 股）、Tier 1 並行槽位上限降為 `YELLOW_REGIME_A_SLOTS` = **1 檔**。
   - `RED_LOCKOUT` 或狀態未知：第一段 0 股、槽位上限 0，禁止建倉。
2. **Tier 1 槽位口徑**：僅計入「曾收過 Tier 1／T+1 P1 准入卡（乾跑並計入本輪已放行第 1 段預留數）**且**目前仍持有非零股數」的標的（多空皆算，排除 `CASH_EQUIVALENT_SYMBOLS` 與 −1x／−3x ETF，並排除待評估標的自身）；若持股數缺值或 T+1 准入紀錄對應不到事件標的，一律回傳 `None`（fail-closed 阻擋）。
3. **單一個股上限百股檢核與配置下限籌資**（令 $\varepsilon = 10^{-9}$）：
   - **百股佔比上限**：$100 \times S / \text{NAV} \times 100\% \le \text{cap} + \varepsilon$，$\text{cap}$ 為 §2.27 上限表的單一個股上限（`single_name_cap_pct`，缺值或無效即阻擋）。套用於 Tier 1 第一段與 T+1。
   - **籌資與 BOXX 下限**：買進款由 `fund_entry` 依「超出下限的可動用現金 → 超出下限的 BOXX → 未被 CC 鎖定的 SPY／QQQ」籌措（§2.26）；下限取自當下的配置目標，不再是固定百分比。方案被拒即阻擋，`evaluate_regime_a_capital` 會自 `buy` 遞減搜尋至 1 股，給出可建倉的建議股數 `suggested_max_shares`（「可改以 N 股建倉」，N 不超過 §2.27 定股股數），否則註明「無可建倉股數」。

#### 2.10.2 Tier 1 動態評分與中價位加分（`ch1_scoring.py`、`option_liquidity.py`）

Tier 1 自選池每輪先載入快照再依 `rank_ch1_candidates` 由高到低排序（同分依標的字母序）：
$$
\text{BaseScore} = 10 \cdot \sum_{k \in \{W, 3D, D, 65m\}} \mathbb{I}(M_k > 0) + 3 \cdot \operatorname{clip}\!\left(\frac{W_{\text{call}} - S}{S} \times 100,\ 0,\ 10\right) + 10 \cdot \mathbb{I}(\text{NetGEX} > 0)
$$
$$
\text{Score} = \text{BaseScore} + 20 \cdot \mathbb{I}\!\Big(S \in [150.0,\ 265.0] \;\wedge\; \text{OptionLiquidityHigh}\Big)
$$
- **中價位區間**：`MID_PRICE_MIN = 150.0` 至 `MID_PRICE_MAX = 265.0`（含容差 $\varepsilon = 10^{-9}$）。
- **期權流動性定義（`is_high_option_liquidity`、`load_option_liquidity`）**：僅於現價落於中價位區間時查詢；取最近一筆 DTE 介於 `22–45` 天（`OPTION_LIQUIDITY_DTE_MIN/MAX`）的合約鏈（`prune_pct=0.1`），尋找履約價最接近 $S$ 的 ATM Call，若 `bid >= 0`、`ask > 0`、`ask >= bid` 且買賣價差相對中價 $\frac{\text{ask} - \text{bid}}{(\text{bid} + \text{ask}) / 2} \le 10\%$（`OPTION_LIQUIDITY_MAX_SPREAD_RATIO = 0.10`），即為高流動性（加 20 分 `MID_PRICE_BONUS`）；逾時（10 秒）或報價缺失回傳 `None`（不加分）。

### 2.11 第 0 段探針：超跌反轉（軌道 2A，僅盤中路由為 B）

第 0 段探針即第 0 段 A：全帳戶共用 1 槽、名目至多 2.5% NAV、實際停損寬度至多 3.5%。卡片與否決原因顯示的通道名稱為 `第 0 段 A（超跌反轉｜軌道 2A）`；程式代碼仍為 `STAGE0`。開放與否看路由旗標 `allow_channel2`：即時路由判 B 時開放，含盤中單日微破形成的 `AB_ALERT`（此時體制記為 A）；`B_HOLD` 不開放（§2.4.1）。

**紅線（任一成立即 `BLOCKED`，缺值一律視為成立）**：

| 紅線 | 放行條件 | 來源 |
| :--- | :--- | :--- |
| VTS | 有限正值且 $\le 1.00$（`STAGE0_MAX_VTS_RATIO`） | 本輪 tick 的體制輸入 |
| HY OAS | 生效層級（`effective_throttle_tier`）為 `NORMAL` 或 `CAUTION`；`REDUCE`、`SYSTEMIC`、綠燈但遲滯鎖定（視為 `REDUCE`）、資料不可用或尚無任何 FRED 觀測（`last_fred_date` 缺值）一律封鎖 | `_hy_oas_state` |
| MDD | 燈號 `NORMAL`，且出自近期的真實收盤讀值（與加碼相同的 `_confirmed_mdd_level`） | `mdd_guard_service`；讀取失敗視為未知 |

紅線只限制新探針，不改變既有第 0 段持倉的出場規則（§2.14）。

令 $P_c$ 為前收、$P_o$ 為今開、$L$ 為盤中低點。殺幅（pin depth）以前收與今開中較高者起算：

$$
\text{drop} = \max(P_c, P_o) - L, \qquad \text{drop} \ge 1.2 \times \text{ATR}_{1D} - \varepsilon
$$

**停損分兩層**。先取基準低點（20 日 LVN 下緣僅在為有限值且 $L_{\text{LVN}} \ge L \times (1 - 1.5\%)$（射程內，`STAGE0_LVN_MAX_BELOW_LOW_PCT`，PRE_CALIBRATION）時參與取低，射程外不採用並加註「20 日 LVN 低於盤中低點逾 1.5%（射程外），停損不採用」）：

$$
\text{Base} = \begin{cases} \min(L,\ L_{\text{LVN}}), & L_{\text{LVN}} \ge L \times (1 - 1.5\%) \\ L, & \text{其他} \end{cases}
$$

1. **否決用停損**（只用於否決，不出現在卡片上）：$\text{Stop}_v = \text{Base} \times (1 - 2.0\%)$，須同時滿足寬度 $(S - \text{Stop}_v)/S \le$ `STAGE0_STOP_MAX_PCT = 8.0%`（嚴格大於即否決，剛好 8.0% 放行）與 $(T_{\text{up}} - S)/(S - \text{Stop}_v) \ge 1.50 - \varepsilon$。
2. **實際停損**（股數、風險、體制 B 合併檢核與卡片一律用它；卡片 R/R 由它重算）：

$$
\text{Stop} = \max\big(\text{Base},\ S \times (1 - 3.5\%)\big), \qquad \text{Risk} = S - \text{Stop}, \qquad \text{R/R} = \frac{T_{\text{up}} - S}{\text{Risk}}
$$

$3.5\%$ 為 `STAGE0_STOP_CAP_PCT`。$\text{Risk} \le 0$（現價不高於基準低點）即否決。否決一律看否決用停損，因此收緊實際停損不會讓原本因寬度或 R/R 否決的訊號通過。

**殺幅門檻**：殺幅倍數為 `STAGE0_PIN_ATR1D_MULT = 1.2`（原 1.5），仍須同時觸及支撐（鎖 2 的支撐鎖不變）。

$T_{\text{up}}$ 為上方目標價，由呼叫端提供，計畫定義為 min(Gamma Flip, 首道 CallWall)（Q16）；缺失時 R/R 無法計算、視為不足。股數取四個上限的最小值，再以虧損上限逐股回退校正：

$$
n = \min\Big(15,\ \Big\lfloor \tfrac{2.5\% \cdot \text{NAV}}{S} \Big\rfloor,\ \Big\lfloor \tfrac{(2.5\% - u)^{+} \cdot \text{NAV}}{S} + \varepsilon \Big\rfloor,\ \Big\lfloor \tfrac{0.2\% \cdot \text{NAV}}{\text{Risk}} \Big\rfloor\Big)
$$

$u$ 為現有第 0 段持倉合計佔 NAV 的百分比。若 $n \cdot (S - \text{Stop}) / \text{NAV} > 0.2\% + \varepsilon$，則逐股減一直到符合；$n < 1$ 即否決。資金佔比 $= n \cdot S / \text{NAV} \times 100\%$。上式 $n$ 為原通道股數，出卡股數再依 §2.27 縮減（停損沿用本節）。目標股數區間 10～15 股中，10 只是備註門檻：$n < 10$ 仍可進場，但附「受上限壓縮」備註。進場前並須通過 §2.12.1 體制 B 雙軌合併上限檢核與 §2.25 的探針槽位（1/1）。

#### 第 0 段 B 提示（僅呈現，不開啟交易）

`/x` 通道路由面板（`cogs/embed_builders/_x_channel_route.py`）在通道 4 路由，且面板首牆 R/R（近月 CallWall）低於 1.00（`rr_min`，無法計算亦同）或面板上方空間低於 2.0%（`room_min`）時，加一行「🐟 第 0 段 B 檢查：… → 符合候選／未達標／[第 0 段已關閉]」：

| 檢查 | 門檻 |
| :--- | :--- |
| 20D 乖離：現價相對近 20 個已收盤交易日**最低價**的漲幅 | $\le +12.0\%$（`STAGE0B_MAX_DEV_20D_PCT`） |
| 65m 動能 | $> 0$ |
| 15 分相對量 | $\ge 1.5$ 倍（`STAGE0B_MIN_RVOL_15M`） |
| R/R | $\ge 0.60$（`STAGE0B_MIN_RR`）；上方目標取 DTE ≥ 5 CallWall 與現價上方已確認 STO 硬封頂的較低者，風險沿用通道 4 停損 |
| 關閉條件 | 體制 C、VTS 高於 `STAGE0_MAX_VTS_RATIO`（1.00）、HY OAS 生效層級非 🟢／注意、逃生閥封鎖新倉中、MDD 燈號非 `NORMAL` |

四項檢查缺值顯示 N/A 且不算通過。關閉條件任一成立即標「[第 0 段已關閉]」；體制、VTS、HY OAS、逃生閥或 MDD 任一未知時同樣標示並附「（狀態未知）」。

本提示不影響任何進場閘門、股數或推播。

### 2.12 RS 龍頭零股：小倉突擊（歸屬 Tier 1，僅 Regime B）

> **RS 龍頭零股新倉目前停用**（`CH3_NEW_ENTRIES_ENABLED = False`，`push_engine_ch1.py`；2026-12-28 使用者決定：體制 B 下 RS 龍頭零股不開新倉）。評估器與路由旗標不變、照常執行；原本會是 `ENTRY`／`WATCH` 者只寫一列 `INFO`（原因「RS 龍頭零股新倉已停用（使用者決定：體制 B 下 RS 龍頭零股不開新倉）」與原評估結果），不送 P1／P2 卡、不寫進場卡帳本、不佔交易額度、不記籌資指令、不預約槽位。`ENTRY` 當輪仍不往下評估通道 4；單一標的的流程與停用前相同；但因不再預約槽位，同輪其他符合 RS 龍頭零股的標的不再轉為 BLOCKED，故也不會往下評估通道 4。既有 `RS_LEADER` 持倉的出場與停損照舊。以下規則描述評估器本身與開關開啟時的行為。

令 $W_0$ 為原 CallWall、$W_1$ 為新 CallWall。突破判定與逼近觀察（Q17：2.0%）：

$$
\text{突破} \iff \text{放量突破旗標} \wedge S > W_0, \qquad \text{WATCH} \iff \text{非突破} \wedge 0 < \frac{W_0 - S}{W_0} \times 100\% \le 2.0\% + \varepsilon
$$

落在逼近區間時另須通過共通否決才回 WATCH（§5.2）。進場另須 $W_1 > W_0$ 且 $W_1 > S$。風險與股數（無結構失效線，也不計算 R/R）：

$$
\text{Risk} = \max\big(2.0 \times \text{ATR}_{15m},\ 2.0\% \times S\big) \le 10.0\% \times S + \varepsilon, \qquad \text{Stop} = S - \text{Risk}
$$

$$
n = \min\Big(\Big\lfloor \tfrac{10\% \cdot \text{NAV}}{S} \Big\rfloor,\ \Big\lfloor \tfrac{1.0\% \cdot \text{NAV}}{\text{Risk}} \Big\rfloor\Big)
$$

$n \le 0$ 即否決。$n$ 與停損為原通道值，出卡股數與最終停損見 §2.27。同時最多持有 1 檔（`RS_MAX_ACTIVE`），已有任何 RS Leader 持倉時回傳 `BLOCKED`。若存在已通過兩階段驗證之確認 STO 硬封頂 $C_{\text{STO}}$（`CONFIRMED_HARD_CAP` 或顯式 `sto_cap_price > 0`，見 §2.22；`_resolve_sto_cap` 忽略非正數 `sto_cap_price` 並過濾非硬封頂提示為 `strike > spot`），須滿足 $C_{\text{STO}} > S$ 且上行空間 $(C_{\text{STO}} - S)/S \times 100\% \ge 2.0\% - \varepsilon$（`RS_MIN_STO_CAP_ROOM_PCT`），有效上限取 $\min(W_1, C_{\text{STO}})$；未確認警示與短週期僅附註記不阻擋進場。`session_vwap` 缺失、非有限值或 $\le 0$ 一律否決，且須 $S \ge \text{session\_vwap} - \varepsilon$；選填欄位 `stock_gamma_flip` 若有提供須有效且 $S > \text{Flip}$，`momentum.m15` 若有提供須 $> 0$，`has_heavy_put_bto = True` 即否決。進場前並須通過 §2.12.1 體制 B 雙軌合併上限檢核。

#### 2.12.1 體制 B 雙軌合併上限與跨通道權益預算（`capital_guard.py::check_regime_b_cap`, `available_equity_budget`）

第 0 段探針與 RS 龍頭零股共用體制 B 雙重合併硬上限（含容差 $\varepsilon = 10^{-9}$；任一輸入或持倉停損缺值、或停損虧損筆數少於現有體制 B 持倉數時，一律 fail-closed 阻擋並列出所有原因）：

1. **雙軌總曝險上限**：$\sum \text{Stage0\%} + \text{RS\_Leader\%} + \text{Candidate\%} \le 22.0\%$ NAV（`REGIME_B_MAX_TOTAL_PCT`）。
2. **停損虧損合計上限**：現有體制 B 持倉與本筆候選的停損虧損合計 $\le 1.4\%$ NAV（`REGIME_B_MAX_STOP_LOSS_PCT_NAV`）。

買後 BOXX 下限不在此檢核，由進場籌資（`fund_entry`，§2.26）以配置目標把關。

**納入場內通道 4 時之跨通道權益總預算（`available_equity_budget`）**：
- **衛星權益口徑**：已用權益 = 非 BOXX 權益 − 核心指數（SPY／QQQ）市值（`core_index_equity`，未知則回傳未知、不建倉）。
- **體制 A**：衛星權益上限 `REGIME_A_MAX_EQUITY_PCT = 60.0%` NAV。
- **體制 B（含通道 4）**：衛星權益上限 `REGIME_B_WITH_CH4_MAX_TOTAL_PCT = 25.0%` NAV；既有第 0 段探針＋RS 龍頭零股自身雙軌上限仍維持 22.0%。HY OAS 減碼時套用基準上限，系統性壓力時可用預算為 0。
- **體制 C／UNKNOWN**：可用權益預算恆為 `0.0`。

### 2.13 −3x 無條件清倉（第四層，P0）

僅適用於 SQQQ、SPXU、SOXS（`MINUS3X_ETF_SYMBOLS`）；其他代號回傳不動作（action 為 `HOLD`、priority 為 `"NONE"`）。底層對應（Q11）：SQQQ → QQQ、SPXU → SPY、SOXS → SOXX（`MINUS3X_UNDERLYING`）。令 $\text{VTS}$ 為波動率期限結構比、$S$ 為 SPY 現貨、$F$ 為 Gamma Flip、$D_{\text{hold}}$ 為持有交易日數、$M_{\text{und}}$ 為底層日線 SQZ 動能（Squeeze Momentum），$\varepsilon = 10^{-9}$，緩衝 $\text{buffer}$ 與 §2.1 同義。**五項條件為 OR**，任一成立即觸發清倉：

$$
\text{Liquidate} \iff \underbrace{\text{VTS} < 1.00 - \varepsilon}_{\text{①}} \;\vee\; \underbrace{S \ge F - \varepsilon}_{\text{②}} \;\vee\; \underbrace{D_{\text{hold}} \ge 10}_{\text{③}} \;\vee\; \underbrace{\text{buffer} \ge -1.0\% - \varepsilon}_{\text{④}} \;\vee\; \underbrace{M_{\text{und}} > 0}_{\text{⑤}}
$$

- ①②③ 來自既有函式 `evaluate_minus3x_exit`（`regime_hedge_sizing.py`，由 PR #287 引入；③ 的上限為 `MINUS3X_MAX_SWING_TRADING_DAYS` = 10），本引擎先呼叫它再追加 ④⑤，不改寫既有函式。
- ④ 的門檻為 `MINUS3X_EXIT_MIN_BUFFER_PCT` = −1.0；緩衝 ≥ 0%（即 ②）時 ② 與 ④ 會同時列為原因，兩者範圍重疊、④ 較廣。
- ⑤ 為嚴格大於 0；動能缺失（`None`、布林、非有限值）時該條件不判定。
- **無效資料不判定、不觸發**，並於 notes 註明哪項條件因資料無效而未判定：VTS 須為有限且 > 0（否則視為缺失）；持有交易日數須為非負的整數值（負值、小數、NaN 視為缺失）；現貨或 Flip 無效時 ②④ 皆不判定。
- 觸發時回傳 `LIQUIDATE_MINUS3X`、優先級 P0，`schedule_next_day = True`，notes 首項為「次日 09:55 ET 重推提醒，10:00 ET 開盤穩定後無條件全數清倉轉回 BOXX」；五項條件皆未成立時回傳 `HOLD`、priority 為 `"NONE"`（不動作的決定一律以 `"NONE"` 表示，不是 P0／P1／P2）。
- **LIVE 實推（由 `/notif_settings` 之 `push_engine_p0_risk` 控制，`cogs/trading/minus3x_live_scheduler.py`）**：本節判定由 `Minus3xLiveSchedulerCog` 在尾盤核心（收盤前 30 分起 15 分鐘）與收盤後 15 分（起 15 分鐘）兩個視窗（半日市為 12:30／13:15）執行（無環境變數旗標，只要為 leader、通過 `is_memory_safe()` 且為 NYSE 交易日即運作）。逐項行為如下：
  - **持倉判定**：股數取自 `get_holding_quantities_strict`。**缺值、NaN、非數值為未知**（不當成 0）；**股數為負是空頭部位，不是多頭持有**，與已知為 0 相同——靜默略過，不排程、不送缺失卡（本規則只清倉多頭 −3x）。
  - **觸發**：觸發者排入次一交易日的 LIVE `MINUS3X_LIQUIDATE` 並推一張 P0 卡（`dedup_key` 去重）。排程寫入成功但推播失敗時，同日仍在 `PENDING` 的列會在下一輪（視窗內）補推；`notify()` 以去重鍵冪等，不會重複。盤後視窗因股數未知、評估輸入缺失或卡片被拒而改走缺失卡路徑，或當日漏跑補送遇到尚無明確結果的標的時，若當日已有清倉排程且該列仍 `PENDING`、執行日未到，則不送缺失卡，改以原去重鍵補推 P0 卡（`push_live_minus3x_p0_`）；執行日當天起不補推（由 09:55 提醒接手）。次日 09:55 ET 推提醒，10:00 ET 起（寬限至 10:20 ET）重新確認仍持有後推執行卡（清倉屬出場，不占每日熔斷額度）。執行與逾期階段查無持股時，須在不同輪次（每分鐘一輪）連續 2 次確認才標 `CANCELLED`；寬限內未確認者由同日逾期階段接續查核。
  - **逾期**：寬限後仍未處理、且執行日在回看窗（7 個日曆日）內者，於 **09:55 ET 之後**推一張逾期卡（09:55 之前不推）；執行日早於回看窗的殘留列不再推播，逐筆標 `CANCELLED` 並記 log——每一筆未結案列最終都會走到終態（確定已不持有者亦為 `CANCELLED`）。
  - **無效資料（D16）**：上段「無效資料不判定、不觸發」在 LIVE 的對應處置：持有 −3x 卻股數未知或評估輸入缺失而無法判定時，**不排程、不推清倉**，改在盤後視窗推一張「資料缺失，無法判定 −3x 出場」說明卡（每使用者／標的／日一張，非清倉建議；尾盤視窗只靜默重試）。當日已有清倉排程的標的不送缺失卡，避免與清倉卡矛盾；排程讀取失敗時下一輪重試。
  - **漏跑補送（不得靜默）**：完成旗標與逐「使用者／標的」結果存於永久 kv 鍵 `minus3x_live_state`（刻意不用 `push_live_` 前綴：該前綴的去重旗標 3 日後即被清理，跨週末或連假會遺失）。(1) 當日收盤後 30 分仍未完成者，下一個合格 tick 補送；(2) 每個交易日 **09:55 ET 之後**的第一個合格 tick 檢查**前一個 NYSE 交易日**是否完成，未完成則對仍持有（或股數未知）且該日尚無明確結果的 −3x 標的補送缺失卡，涵蓋跨午夜停機、週末與連假；只回看前一交易日，連續多日停機時只對前一交易日送卡。只回看到「首次啟用日」（第一個合格 tick 記錄於狀態內），啟用之前的日子不算漏跑。
  - **只送給沒被評估的標的**：補送卡不會送給當日已評估（含未觸發）、已排程清倉或已收缺失卡的使用者／標的；單一使用者持續失敗不會連累其他使用者收到「評估未完成」。狀態或持倉讀取失敗時不送、下一分鐘重試。評估視窗內若永久狀態讀取失敗，仍照常評估，但**不記該視窗完成**，下一分鐘重跑（決策冪等）。
  - **頻道開關與舊狀態相容**：使用者於 `/notif_settings` 關閉 `push_engine_p0_risk` 時，排程標記 `CANCELLED`、不推播；另保留對 `minus3x_live_state` 舊欄位 `disabled` 的相容清除（若歷史狀態曾寫入 `disabled`，首個合格 tick 會重置首次啟用日為當日並清除該標記；沒有此標記的真實停機仍照常補送缺失卡）。
  - **狀態損毀自動重建**：永久狀態讀得到但結構無法解析時記 ERROR 並重建——保留可解析的首次啟用日（解析不出則取當日）、明確的 `disabled` 與可解析的逐日完成紀錄（日期鍵必須是標準 ISO 日期 `YYYY-MM-DD`，否則視為損毀並丟棄）後覆寫，漏跑補送不會永久停擺；讀取例外（暫時性錯誤）不重建，下一輪重試。
  - **已知限制（issue #311-6）**：尾盤評估完成即視為整日完成。若盤後 VERIFY 視窗漏跑（停機、重啟或記憶體不安全），尾盤之後才成立的觸發條件不會在當日補評，要到次一交易日尾盤才會被看到（漏跑補送也不會送卡，因為該日已標記完成）。

### 2.14 持倉出場規則（第四層：尾盤確認、體制 C 零股、第 0 段時間停損、盤後破底、停損觸價）

以下規則在 `exits_positions.py`，皆為純函式，價格比較以 $\varepsilon = 10^{-9}$ 為容差，「嚴格低於」表示 $x < y - \varepsilon$，因此剛好等於不觸發。

**尾盤確認（action 為 `ROTATE_TO_BOXX`，P0）**：令 $C_t$ 為尾盤收盤價、$W_{\text{put}}$ 為負 GEX 的 PutWall（須由呼叫端確認其為負 GEX，否則傳 `None`）、$W_{\text{brk}}$ 為突破牆：

$$
\text{Rotate} \iff \big(C_t < W_{\text{put}} - \varepsilon\big) \;\vee\; \big(\text{channel} = \text{RS\_LEADER} \;\wedge\; C_t < W_{\text{brk}} - \varepsilon\big)
$$

收盤價缺失或無效（非有限或 ≤ 0）不動作；牆價無效者該項不判定。觸發時日線 SQZ 動能 $D < 0$ 加註「動能加速轉空」。函式本身不檢查時間，「15:30 ET（半日市為收盤前 30 分）」由呼叫端依 §2.8 決定。

**體制 C 的 RS 龍頭零股**（`LIQUIDATE_ODD_LOT`，P0）：只看體制，體制 $= \text{C}$ 才觸發；A、B、UNKNOWN 一律不動作。函式不檢查股數，是否為零股由呼叫端判斷。

**第 0 段時間停損（Q14，action 為 `TAKE_PROFIT_TO_BOXX`，P0）**：令 $n$ 為持有交易日數，$T$ 為反彈觸及 Flip 或第一道 CallWall，$V$ 為帶量突破（僅 `is True` 才算），$R$ 為「帶量收復 Flip 且帳面獲利 $> 0$」：

$$
\text{TimeStop} \iff (n \ge 5) \;\vee\; \big(3 \le n < 5 \;\wedge\; \neg R \;\wedge\; T \;\wedge\; \neg V\big)
$$

$n \ge 5$ 無條件出場；$R$ 成立時未滿 5 日不出場，只加註「提示併入右側第一段」，滿 5 日仍出場並附同一註記。$n$ 缺失或為負時不動作。

**盤後破底（Q15，action 為 `BREAKDOWN_EXECUTE`，P0）**：令 $k$ 為開倉距今的交易日數、$C$ 為收盤價、$L_{\text{swing}}$ 為波段低點（由呼叫端計算，回看 `BREAKDOWN_SWING_LOOKBACK_SESSIONS` = 10 個 session）：

$$
\text{Breakdown} \iff 0 \le k \le 5 \;\wedge\; C < L_{\text{swing}} - \varepsilon
$$

$k = 5$ 仍適用，$k > 5$ 不適用（不動作）；$k$ 缺失或為負、價格無效亦不動作。通道（CH1／STAGE0／RS_LEADER）只出現在原因文字，不影響判定。觸發時 `schedule_next_day = True`，notes 為「次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，10:00 ET 開盤穩定後無條件砍倉」。

**Tier 2 日線 8／21 EMA 出場**（`evaluate_tier2_ema_exit`；僅 `CH1` 且 `position_tier = TIER2_HTF_PROBE` 的引擎持倉，升級為 Tier 1 後改依下述 Tier 1 規則）：在既有盤後驗證節點（`POS_POST_CLOSE_VERIFY`，節點時間未改）內，破底等檢核跑完後另起一輪。序列＝本交易日之前的已收盤日線，加上本日報價（收盤取現價、低點取當日最低價）。令 $C_t$ 為本日收盤、$E^{8}_t$／$E^{21}_t$ 為含本日的日線 EMA（SMA 起算），連續日數 $s$ 為自本日往回、開倉日（含）以後連續滿足下式的天數（開倉日未知則看整段序列）：

$$
\text{Below}_8(i) \iff C_i < E^{8}_i - \varepsilon
$$

$$
\text{Exit}_{21} \iff C_t < E^{21}_t - \varepsilon
$$

「跌破」一律為嚴格低於，剛好等於不觸發。依序判定：

| 判定 | 條件 | 動作 |
| :--- | :--- | :--- |
| `EXIT_21` | $\text{Exit}_{21}$（不論 $s$） | P0 全數出清卡（`TIER2_EMA21_EXIT`，頻道 `push_engine_p0_risk`，去重鍵 `push_live_pos_exit_{user_id}_{symbol}_VERIFY_TIER2_EMA21_EXIT_{date}`），並以 `BREAKDOWN_EXECUTE` 排定次一交易日出清（09:55 ET 提醒、10:00 ET 執行） |
| `WATCH_8` | $s = 1$ | P2 觀察卡：下一交易日未站回 8 EMA 時，減半或把停損移至跌破日低點 |
| `ACT_8` | $s = 2$ | P2 處置卡：減半（股數向下取整）或上移停損；二者皆不可行時維持現有停損 |
| `LOG_8` | $s \ge 3$ | 只寫 log |

- **停損建議**：只有跌破日（連續段首日）低點有效、低於本日收盤且高於現有停損（或現有停損未知）時才建議移動；停損未知時卡片註明「請勿下調任何既有停損」。8 EMA 卡走 `push_engine_p2_watch`，去重鍵 `push_live_tier2_ema8_{user_id}_{symbol}_{date}`，確認送達前視窗內重試。
- **破底優先**：本日盤後破底 P0 **已確認送達**時不再評估 21 EMA 出場；只是觸發而未確認送達時，21 EMA 出場照常評估。破底觸發的部位不出 8 EMA 卡。
- **CC 先平倉**：依本節末「賣股卡的 Covered Call 提醒」規則（以登記部位現況判定，不讀持久化旗標），8 EMA 觀察／處置卡亦同。
- **資料缺漏重試**：日線不可用、取不到現價、報價日期早於（或不等於）本交易日，一律為 `DATA_GAP`：記錄資料缺漏、節點不標記完成，於視窗內重試；不視為「不需出場」。報價日期未知時仍採用該報價。

**Tier 1 日線 8／21 EMA 出場**：同一盤後節點、同一組判定（`evaluate_tier2_ema_exit`），適用 `CH1`／`RS_LEADER`／`CH4` 且生效層級為 `TIER1_ATTACK`（`position_tier` 為空時取 `default_position_tier(channel)`）、股數不為 0 的引擎持倉；`STAGE0` 一律不適用。CH4 持倉另列清單，不進第 0 段時間停損／盤後破底迴圈。

**啟用日**：盤後節點每次執行在任何提早返回之前，以 `record_rule_activation(mode, "TIER1_EMA_EXIT", trade_date)`（`INSERT OR IGNORE`，首次寫入為準）記錄並讀回啟用日 $A$（資料表 `push_engine_rule_activation`，不用設定檔、環境變數或 kv 鍵）。寫入或讀取失敗時本輪**不評估任何 Tier 1 部位**、節點不標記完成；Tier 2 照常。

**跌破段起始日** $d_s$（`below_ema21_streak_start`）：到本日為止連續 $C_i < E^{21}_i - \varepsilon$ 那一段的第一個交易日；可取得的 21 EMA 全部都在跌破中時起始日未知，一律視為早於 $A$。令 $o$ 為開倉日（未知則不判）：

$$
\text{FullExit} \iff \text{Exit}_{21} \;\wedge\; d_s \ge \max(A, o) \;\wedge\; \neg\,\text{BuyAndHold} \;\wedge\; \neg\,\text{Carried}
$$

停機期間錯過的跌破在下一次盤後掃描仍會全數出清；上線前已在 21 EMA 下方的部位在該段內永遠不出全數出清卡（站回後再跌破才適用）。\n\n**豁免的持久化**：歷史日線每天重抓，除息調整或資料修正可能把段內某日改到 21 EMA 上方、使 $d_s$ 後移。因此只要因跌破段本身不出清（早於啟用日、早於開倉日、起始日未知或下述延續豁免），就把本交易日寫入 `push_engine_positions.ema21_exempt_through`（$x$）；寫入在賣出指示判斷之前、與提醒是否送達無關，寫入失敗即重試，僅因長期持有而不出清時不寫。令 $d_{ok}$ 為 $d_s$ 的前一根日線日期（起始日未知時無值）：\n\n$$\n\\text{Carried} \\iff x \\text{ 有值} \\wedge (d_{ok} \\text{ 無值} \\vee d_{ok} \\le x)\n$$\n\n$\\text{Carried}$ 成立時一律不全數出清；只有日期晚於 $x$ 的日線站回 21 EMA（含停機日）才解除。僅因延續豁免而不出清、且先前已送過提醒者不再送。

| 情境（依序判定） | 動作 |
| :--- | :--- |
| 本日盤後破底 P0 已確認送達 | 不評估（同 Tier 2） |
| CH4 且次一交易日已有 `CH4_TIME_STOP` 排程、其 P0 今日已送達 | 不評估 EMA |
| 缺日線、缺現價或報價日期非本交易日 | `DATA_GAP`：不出卡、重試；視窗最後一輪仍缺則提醒一次 |
| 收盤跌破 21 EMA、`buy_and_hold` 讀不到（含登記持股查無該標的） | 兩張卡都不出、重試 |
| 收盤跌破 21 EMA、$d_s \ge \max(A, o)$、非長期持有且未延續豁免 | P0 全數出清（`TIER1_EMA21_EXIT`，去重鍵 `push_live_pos_exit_{user_id}_{symbol}_VERIFY_TIER1_EMA21_EXIT_{date}`），排 `BREAKDOWN_EXECUTE`；CH4 已有未送達的時間停損排程時只送 P0、不新增第二列 |
| 收盤跌破 21 EMA、其餘 | P2 提醒（`push_engine_p2_watch`，去重鍵 `push_live_ema21_reminder_{user_id}_{symbol}_{date}`），每個跌破段一次 |
| 未跌破 21 EMA、$s = 1$ | P2 8 EMA 觀察卡（`TIER1_EMA8_WATCH`） |
| 未跌破 21 EMA、$s = 2$ | P2 8 EMA 處置卡（`TIER1_EMA8_ACT`） |
| 未跌破 21 EMA、$s \ge 3$ | 只寫 log |

- **P0 內容**：備兌提醒在第一行；卡片註明本卡優先於同日任何移動停損卡（含通道 4 10MA 移動止盈線更新卡，該卡本身不變），出清前保留既有停損、不得下調。送達確認、重試與次日 09:55／10:00 流程沿用 Tier 2。
- **提醒卡**：列出不出清的原因（長期持有／跌破段始於啟用日之前／始於建倉日之前／起始日早於可取得資料）、備兌提醒、「本卡不是賣出指示」、維持既有停損不得下調。確認送達後才以 `set_ema21_reminder` 寫入 `push_engine_positions.ema21_reminder_streak_start`；與目前 $d_s$ 相同就不再送（重啟、kv 鍵清除後亦同）。頻道關閉時不落庫，下一個交易日再試。
- **8 EMA 卡**：連續日數自 $\max(o, A)$ 起算，因此啟用日一律從第 1 日開始；去重鍵 `push_live_tier1_ema8_{user_id}_{symbol}_{date}`。長期持有部位只提醒，不給減半或移動停損指示，也不附備兌賣股提醒；其他部位有停損建議時另註明「停損只可上移」。
- **賣出指示並存時**：盤後破底已觸發、CH4 次日時間停損已排程，或本日乾跑日誌已有該使用者該標的放行的出場卡（`EXIT` 事件且判定 `WOULD_PUSH`，例如尾盤確認、通道 4 強制清倉、停損觸價；保本卡除外）時，不出 21 EMA 提醒與 8 EMA 卡；21 EMA 全數出清 P0 照送。\n- **與通道 4 時間停損**：同日 `TIER1_EMA21_EXIT` 已交付時，盤後通道 4 節點不再送 T+3 時間停損卡、不新增第二列排程。
- **資料缺漏提醒**（兩個層級皆適用）：節點視窗最後一輪（`now + 5 分 >= 視窗結束`）仍為 `DATA_GAP` 時，每人每標的每日送一張 P2「今日無法評估 8/21 EMA，請人工檢查」（去重鍵 `push_live_ema_data_gap_{user_id}_{symbol}_{date}`），不是賣出指示。

**賣股卡的 Covered Call 提醒**：適用於尾盤確認（`CH1`／`STAGE0`／`RS_LEADER`）、體制 C 的 RS 龍頭零股清倉、第 0 段時間停損、盤後破底、Tier 1／Tier 2 日線 EMA 出場（含提醒卡與 8 EMA 卡；長期持有部位的 Tier 1 8 EMA 提醒除外）、通道 4 體制 C／MDD 強平、總經前夕尾盤平倉、T+3 時間停損、+2x ETF（QLD／SSO）退出卡（出場條件見 [`04_dynamic_rollover_state_machine.md`](04_dynamic_rollover_state_machine.md) §2.13）、體制 C 分派卡的通道 4 清倉行，以及 `BREAKDOWN_EXECUTE`／`CH4_TIME_STOP` 的提醒卡與執行卡。通道 4 保本卡與移動止盈卡不是賣股指示，不加；−3x 卡不變。

- **判定來源**是出卡當下的登記部位（`get_user_portfolio` → `_cc_flags_from_portfolio`），**不讀** `push_engine_cc_flags`（CC 平倉後該旗標仍停在「有」）。有 short call 時寫「先平倉 Covered Call 再賣股」；沒有則不加；部位讀取失敗、任一列無法解析或該標的 call 列股數無效時寫「若有賣出中的 Covered Call，請先平倉再賣股」。
- 體制 C 分派卡只有通道 4 零股清倉行是賣股指示：逐檔依上述規則判定，以「`{symbol}`：」開頭置於內文最前；沒有通道 4 持倉者不加（核心持倉沿用 §3.6 的 CC 紅字）。
- 提醒置於卡片原因的第一行。次日出清排程的 `reason` 於寫入時即帶提醒；先前寫入而缺提醒的 `PENDING` 列以 `update_action_reason` 補寫（失敗則節點在視窗內重試）。
- 提醒卡與執行卡在出卡當下重新判定：先移除 `reason` 內的舊提醒，再依現況加在第一行，因此排程後才平倉 CC 不會繼續出現提醒，讀取失敗則一定出條件句。

**出場卡的送達確認與重試**（`push_engine_dry_run.py`；時間窗與輪詢週期未改）：適用範圍同上一段的出場卡（含 +2x ETF 退出卡與整張體制 C 分派卡），另含通道 4 保本卡、移動止盈卡（P2，頻道 `push_engine_p2_watch`）與非 −3x 的排程提醒／執行卡。

- **已交付**＝持久去重鍵 `push_live_*` 存在，**或**本實例記得該鍵已交給 `notify()`（`on_sent`：確定入列，或 `notify()` 拋例外而可能已入列）。後者缺持久鍵時，之後的 tick 只補寫鍵、不重送。只有 `notify()` 明確回 `False` 才重送。
- 送出後分類：**已交付** → 結案；**未交付且頻道關閉** → 結案並記 WARNING；**未交付且頻道開啟**、或**去重鍵不可讀** → 不結案（盤中卡回 `NOT_DELIVERED`、下一 tick 重送；節點卡不標記節點完成、視窗內重試）。被靜默防火牆擋下者結案並記 WARNING。
- 保本卡只有在結案後才寫入 `breakeven_notified_date`。
- **+2x ETF 退出卡**：出場條件為體制 B／C、VTS > 1.00、SPX 緩衝 < 0%、生效風控模式為保守、HY OAS 黃燈以上（含遲滯鎖定）任一成立；結案後才記為已送，否則下一個盤中 tick 重送（限出場條件仍成立且仍持有時）。收盤狀態未佐證的 `B_HOLD` 不單獨構成出場理由（§2.4.1）。HY OAS 以外的條件在部位首次檢核即違規時，當日只發一則不含賣出指示的寬限提醒卡（去重鍵 `push_live_plus2x_grace_{user_id}_{symbol}_{date}`，未確認送達同樣重送），下一個交易日起仍違規才發退出卡。完整判定見 [`04_dynamic_rollover_state_machine.md`](04_dynamic_rollover_state_machine.md) §2.13。
- **體制 C 分派卡**：任一使用者未結案時，當日分派不記為完成，體制仍為 C 的後續盤中 tick 只補派未交付者；`REGIME` 列、+2x ETF 退出卡與 RS 龍頭出場照常，不等本卡送達。已交付（含持久鍵未寫成功）者只寫稽核列、不重送。
- **通道 4 移動止盈卡**：未結案時盤後節點 `CH4_POST_CLOSE_VERIFY` 不標記完成、於既有視窗內重試（當日日誌不可用、或重試時資料暫缺亦同）。
- 提醒／執行卡**送出後才改排程狀態**（`REMINDED`／`EXECUTED`）；送出前先查去重鍵，已交付者只改狀態。未交付時狀態不變、該節點於既有視窗內重試；視窗結束後該列停在 `PENDING`／`REMINDED`，之後只由 `_phase_overdue` 記錄逾期（`OVERDUE_ACTION` 與 WARNING），**不再補送**（`CH4_TIME_STOP`／`BREAKDOWN_EXECUTE` 除外，見下項）。例外：`LONG_CALL_CLOSE` 只有確認送達才改狀態（頻道關閉時不改），停在 `PENDING`／`REMINDED` 且部位仍在登記中時，由 `_phase_long_call_exits` 每日嘗試補發 P0（不設回看上限，送達後改 `EXECUTED`，§2.31）。
- **清倉排程不因單次讀不到持股而取消**：`MINUS3X_LIQUIDATE`／`CH4_TIME_STOP`／`BREAKDOWN_EXECUTE` 執行前確認持股，須在不同輪次連續 2 次確認不持有才標 `CANCELLED`（同一輪重試不重複計數；讀取失敗或股數無效不算）。本引擎的 `MINUS3X_LIQUIDATE` 執行只寫稽核列、不推卡；實推見 §2.13。
- **CH4 時間停損／破底出場的跨日續辦**：執行卡只有確認送達才記 `EXECUTED`（P0 頻道關閉時不改狀態）。仍未結案者，只在之後交易日的既有執行窗（10:00–10:20 ET）續辦，最多回看 `OVERDUE_LOOKBACK_DAYS` = 7 個日曆日。逾期卡標明原訂執行日、不含「今日 10:00」附註，且僅在仍持有原批次時送出（`acquired_at`，缺值用持倉列建立時間，晚於排程建立日即取消；兩者皆不可讀則保持未結案）；確認不持有即取消、不送卡。去重鍵固定用原執行日。超過 7 個日曆日者不送卡直接 `CANCELLED`，不再擋下升級。取代規則跨 `CH4_TIME_STOP` 與 `BREAKDOWN_EXECUTE` 合併判定：同使用者同標的若有執行日較新的任一類排程（含已 `EXECUTED`），或同一執行日已有任一類 `EXECUTED`，舊列（及同日的兄弟列）不送卡直接 `CANCELLED`；同一執行日兩類皆未結案時只續辦較晚建立的一筆。仍有逾期未結案出場排程、或當日送過逾期出場卡（kv `push_live_late_exit_{user_id}_{symbol}_{date}`）的標的，不出 CC 賣出卡（§2.15）。
- 排程列已存在不再代表「已通知」：盤後破底與通道 4 時間停損照樣送卡，是否送過只看上述判定。
- **不重複全數出清**：持倉當日 21 EMA 出場卡（Tier 1 或 Tier 2）已交付後，不再重送破底 P0。
- **例外**：日線 21 EMA 出場卡（Tier 1 與 Tier 2）在頻道關閉時不結案，視窗內重試，期間重新開啟即補送。
- **已知限制**：「已交付」記號只在記憶體內；持久鍵未寫成功就重啟時可能重送一次。`notify()` 在入列前就拋例外時同樣視為可能已交付，同一實例不再重送。超過節點視窗仍未交付的卡不補送。

**停損觸價偵測**：多單停損單 $(u, s, P_{\text{stop}})$ 與最新價 $P_{\text{last}}$ 滿足 $P_{\text{last}} \le P_{\text{stop}} + \varepsilon$（恰好等於即觸及）時回傳 $(u, s)$；停損價或最新價缺失、非有限或 ≤ 0 者略過；同一 $(u, s)$ 只回傳一次，保留輸入順序。

**多頭停損觸價 P0 卡（防雙巴鎖）與重置語意**（`push_engine_dry_run.py::_phase_stop_touches`、`card_payload.build_long_stopout_card`／`build_long_stopout_lock_card`）：

- 偵測到某使用者某標的的 STOP 委託觸價後，除寫入同日停損鎖（`has_long_stopout_today`）外，每人每標的每日推播一張 P0 卡 `[P0 緊急風控] 標的｜多頭停損觸價（防雙巴鎖）`（頻道 `push_engine_p0_risk`，去重鍵 `push_live_stopout_{user_id}_{symbol}_{date}`）。卡片內容：現價與停損價（缺值顯示「缺值」）、請至券商確認成交並以 `/edit_holding`／`/remove_holding` 更新持倉、同日停損鎖已啟用（Tier 1／第 0 段探針／RS 龍頭零股／通道 4 新倉與加碼推播暫停、−3x 反向 ETF 買進鎖定）、出場／停損預警／排程執行卡照常推送；紅字為「今日已暫停所有新倉、加碼與 −3x 反向 ETF 買進（次一交易日 09:30 ET（冬令 22:30／夏令 21:30 UTC+8）開盤重置）」。
- **過期已成交委託行**：若同一標的在登記持股中已不存在或股數 $\le 0$（舊的已成交 STOP 委託仍留在 `active_orders`），卡片加註「帳上已無此持股：若為已成交的舊委託，請以 `/remove_order` 刪除，否則每個交易日都會再次鎖定新倉」；持股讀取失敗則不加註。
- **通用鎖卡**：停損鎖由其他路徑（T+1 LIVE 管線）寫入時，同一使用者當日尚未收到停損卡者，每日補送一張不含標的與價格的 P0 卡 `[P0 緊急風控] 多頭停損鎖已啟用（防雙巴鎖）`（去重鍵 `push_live_stopout_any_{user_id}_{date}`，以 `has_long_stopout_any_mode` 跨 `DRY_RUN`／`LIVE` 讀取；讀取失敗或結果不是明確的 `True` 則略過、下一輪重試）。
- **鎖會每個交易日重複，直到 STOP 委託被移除**：只要該 STOP 委託仍在 `active_orders` 且最新價仍 $\le$ 停損價，下一個交易日的第一輪輪詢會再度偵測觸價、再度寫鎖並再送一張卡；使用者須刪除該委託（`/remove_order`）才會停止。
- **重置語意**：鎖以美東曆日（`tick.date_text`）為鍵；寫入端（本階段與 T+1 管線）與讀取端都只在正規交易時段（管線另含收盤後 15 分鐘）運作，因此實際上於**次一交易日 09:30 ET 重置**；不套用 23/5 交易日換日規則，**不會在 21:00 ET 換日**。每人每標的每日仍只送一張單檔卡，通用鎖卡每人每日只送一張（去重鍵 `push_live_stopout_any_{user_id}_{date}`）；通用鎖卡則在該使用者任一張單檔卡送達後視為當日已送（單檔卡的 `on_sent` 回呼寫入持久去重旗標 `push_live_stopout_any_{user_id}_{date}`，發送通用鎖卡前先讀此旗標，讀取失敗仍允許發送），因此重啟後不會再補送第二則私訊。重啟後若單檔卡的去重鍵已存在則不重發，也不再重寫 `LONG_STOPOUT` 的 EXIT 日誌列。單檔卡發送出錯時，同一輪僅補送一張通用鎖卡作為後備。**已知限制**：單檔卡出錯時，該輪唯一的 DM 是通用鎖卡，且重啟後價格仍在停損價以下時，單檔卡可能補送一次；若單檔卡的 `notify` 在入列前拋出，因無法確定是否已入列，仍視為已交付，`on_sent` 會寫入通用旗標、並標記該使用者當日已送卡，因此**即使不重啟**，當日也不再送任何通用鎖卡，若實際沒有入列則當日沒有 P0 卡（除非重啟且價格仍在停損價以下時單檔卡補送一次）。

### 2.15 備兌買權（CC）賣出與平倉（第四層）

**CC 賣出（Q26，action 為 `CC_SELL`，P1）**：令 $S$ 為現價、$W$ 為 CallWall、$q$ 為持股數（須為非負的整數值，小數視為無效）：

$$
\text{CCSell} \iff \text{unlock\_full\_cc} = \text{True} \;\wedge\; q \ge 100 \;\wedge\; 0 \le \frac{W - S}{W} \times 100\% \le 1.5\%
$$

距離容差皆含 $\varepsilon = 10^{-9}$；現價高於牆（距離為負）或離牆超過 1.5% 不賣；現價或牆價無效不賣。`unlock_full_cc` 僅布林 `True` 才放行。持股門檻沿用既有 `CORE_HEDGE_MIN_SHARES` = 100。決策附紅字「下單前必先撤銷該批百股之 STOP MARKET 硬停損單，嚴守一券一用」。

**CC 賣出評估失敗的記錄**：每（日期、使用者[、標的]）的評估失敗只在第一次寫完整 traceback，之後同鍵只寫單行 WARNING；評估與送出行為不變。

**CC 賣出卡的盤中接線**（`cogs/trading/push_engine_cc_sell.py::CcSellPhase`，由 `PushEngineDryRunCog` 的 `_phase_cc_sell` 於 Tier 1 階段之後執行；不新增任何時間窗）：

- 啟動條件：正規交易時段內、落在確認期 `CONFIRMATION_WINDOW_ET`（11:30–15:20 ET，冬令 00:30–04:20／夏令 23:30–03:20 UTC+8，皆為換算後的隔日時間；時間窗未改）、即時 `regime.unlock_full_cc is True`。
- 對象：使用者引擎持倉中**非通道 4、且非 Tier 2**（`position_tier != TIER2_HTF_PROBE`）的標的；Tier 2 探針部位不出 CC 賣出卡。嚴格讀取登記持股須 $\ge 100$ 股；CC 旗標必須明確為「沒有 short call」才評估——旗標為 `True`（已有）、`None`（未知）或選擇權登記無法解析一律略過；選擇權登記中沒有該標的的 call 列視為沒有 short call（讀取的是投資組合的選擇權登記，不是 `push_engine_cc_flags` 表）。
- 排除今日出清標的：執行日為今日、狀態 `PENDING`／`REMINDED`／`EXECUTED` 的 `BREAKDOWN_EXECUTE` 或 `CH4_TIME_STOP` 排程所屬標的不評估；排程讀取失敗時本輪略過該使用者。
- 觸發：沿用上述 `evaluate_cc_sell`，**保留「現價在 CallWall 下方 1.5% 以內」的 CallWall 距離條件**（`CC_SELL_WALL_PROXIMITY_PCT = 1.5`；CallWall 取 DTE ≥ 5 CallWall（§2.9.1），僅在其他條件全部成立時載入；缺值或紙牆不出卡、只記 log，不退回近月牆或進場時的 `call_wall_at_entry`）。合約挑選的「最接近 CallWall」亦以該牆位計。通過後取 DTE 25–35 的期權鏈，由既有 `select_cc_contract` 篩選合約（IV 下限依 VIX、Delta 依進場參數組）；無合格合約或期權鏈不可用只寫 INFO、不出卡。
- 頻率：同一（使用者、標的）每 30 分鐘最多評估一次（`CC_SELL_EVAL_INTERVAL`，容差 60 秒）；當日經靜默防火牆放行後不再評估，每人每標的每日最多一張卡。
- 卡片：`[P1 CC 賣出] 標的`（`build_cc_sell_card`，經 `_gate_and_record`、頻道 `push_engine_p1_entry`、去重鍵 `push_live_cc_sell_{user_id}_{symbol}_{date}`），備註含建議口數、到期日、履約價、Δ 與 IV；**紅字為先撤銷該批百股 STOP MARKET 之警語**。本階段不下單、不寫入任何狀態。第六項附牆位基準（§2.9.1）。

**CC 開倉合約篩選（`cc_contract_screen.py::select_cc_contract`）**：當 `unlock_full_cc == True`、持股 $\lfloor q \rfloor \ge 100$（零股禁開）且 $S$、$W$ 有效時，從候選合約池中篩選同時符合以下條件的單腳 `CALL`（缺值／非有限／bool 一律 fail-closed 排除，容差 $10^{-9}$）：
- `DTE` $\in [25, 35]$（`CC_OPEN_DTE_MIN` / `CC_OPEN_DTE_MAX`）
- `Delta` $\in [0.20, 0.25]$（`CC_OPEN_DELTA_MIN` / `CC_OPEN_DELTA_MAX`）
- `IV`（%）依 VIX 取動態下限（`cc_open_iv_floor_pct(vix)`，呼叫 `select_cc_contract` 時以 `vix` 關鍵字傳入）：VIX $\ge 20.0$ 時 $\in [45, 85]$、VIX $< 20.0$ 時 $\in [35, 85]$；VIX 缺值或無效時 fail-closed 採 45%（`CC_OPEN_IV_MIN_PCT` = 45.0、`CC_OPEN_IV_MIN_PCT_LOW_VIX` = 35.0、`CC_OPEN_IV_VIX_THRESHOLD` = 20.0、`CC_OPEN_IV_MAX_PCT` = 85.0）
- `bid > 0` 且 `ask >= bid`

符合者依序挑選**履約價最接近 CallWall**（$|K - W|$ 最小）、其次 `DTE` 較短、履約價較高者；建議口數為 $\lfloor q \rfloor // 100$。

**CC 平倉卡的 Pin Risk 附註**（`exits_hedge_cc.evaluate_cc_pin_risk` → `CcPinRisk`，接線於 `cc_close_scheduler.py`）：以下三者同時成立時，既有平倉卡加一行原因與強調：

$$
0 \le \text{DTE}_{\text{執行日}} \le 2 \;\wedge\; \left|\frac{S}{K} - 1\right| \times 100\% \le 1.0\% \;\wedge\; \frac{\text{mid}}{\text{entry}} \times 100\% > 20\%
$$

- 數值取自掃描日（執行日的前一個交易日）。本判定**不單獨觸發平倉**，只附加在已符合下列平倉條件的部位上。
- 執行日 DTE 不在範圍內視為不適用；範圍內但現價、期權報價或進場權利金缺值時，卡片寫「Pin Risk 未評估」。
- 同合約多批次取殘值最高的一批；預掃寫入的 Pin Risk 原因行在之後的同日併入中保留。

**CC 平倉（Q12，action 為 `CC_CLOSE`，P0）與次日排程（LIVE 已接線）**：令 $g$ 為獲利百分比（賣方定義 $\frac{\text{entry} - \text{mid}}{\text{entry}} \times 100\%$，其中 `mid` 為期權鏈 `MID` 報價且 $> 0$）、$\text{DTE}$ 為剩餘到期日數（須為整數）、$h$ 為距財報小時數：

$$
\text{CCClose} \iff \big(g \ge 50\% - \varepsilon\big) \;\vee\; \big(0 \le \text{DTE} \le 14\big) \;\vee\; \big(0 \le h \le 48 + \varepsilon\big)
$$

三項為 OR；缺失或無效的條件不判定並於 notes 註明（DTE 為負視為無效；財報已過去 $h < 0$ 不觸發）。觸發時 notes 首項為「嚴禁 Roll Down 凹單」，並附紅字警示 **`CC_STOP_RESTORE_WARNING`**（「平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單」）。此規則不分局部與全額（一律全額買回平倉），也不看體制。

- **次交易日排程引擎（`cc_close_schedule.py` + LIVE `CcCloseSchedulerCog`）**：`cogs/trading/cc_close_scheduler.py` 每分鐘執行，於收盤前 10 分（常規 15:50 ET）預掃一次、收盤後 15 分（常規 16:15 ET，缺 `MID` 報價或讀取失敗時每分鐘重試至 20:00 ET）掃描所有短 Call 部位，符合上述三條件任一者寫入 `push_engine_scheduled_actions`（`MODE_LIVE`、`ACTION_CC_CLOSE`）。次一交易日兩次重核仍為短部位後經 `trim_covered_call` 推播：
  - **09:55–10:00 ET**（冬令 22:55–23:00／夏令 21:55–22:00 UTC+8）：推播 `[P0 預告]`（`PRE_EXECUTION_REMINDER`）；
  - **10:00–10:15 ET**（冬令 23:00–23:15／夏令 22:00–22:15 UTC+8）：推播 `[P0 執行]`（`SCHEDULED_EXECUTION`，附上述重掛 `STOP MARKET` 紅字）；
  - **持倉查無**：預告與執行兩時段內，須在不同輪次連續 2 次讀不到短部位才標 `CANCELLED`；時段內重新讀到即照常推播。部位讀取失敗不計。
  - **10:15 ET 起**：未完成者（含尚未確認者）標記 `CANCELLED`（`EXPIRED` 階段）；同一階段也把執行日早於今日、仍 `PENDING`／`REMINDED` 的殘留列（臨時休市、整日停機）標記 `CANCELLED`、不推播，即最晚在下一個交易日的逾期階段收尾。
  - **單一不重複訊號（去重）**：同使用者同合約（以 `get_latest_action` 讀前次排程）在 `CC_CLOSE_REPUSH_TRADING_DAYS = 5` 個交易日內，除非出現前次沒有的**觸發種類**（`PROFIT`／`DTE`／`EARNINGS`／`EXPIRY`；只比種類、不比內嵌數字的原因字串，多批次取聯集）就不再排程；仍重排的情形為：無前次紀錄、前次已 `CANCELLED`、前次為過去日期卻仍 `PENDING`／`REMINDED`（從未送達）、前次內容無法解析（fail-safe 放行並記錄警告）、或距前次已滿 5 個交易日。`EXPIRY`（執行日 DTE ≤ `CC_CLOSE_EXPIRY_MAX_DTE = 2`）不受重推窗限制，每日都排。前次紀錄讀取失敗則整輪略過、下一分鐘重試（不當成「無前次」）。
  - **同日併入**：通過上述重排判定、但當日已排過同一合約時（例如 15:50 預掃已寫入、盤後掃描出現新觸發種類），不另開列，而是併入當日建立、執行日相同且仍 `PENDING` 的那一列：觸發種類取聯集，原因行每類條件（獲利／DTE／距財報）只留一行並取最新數字，口數取本次值。例外：本次掃描沒有獲利行時，沿用既有獲利行與其對應的獲利百分比與平倉中價。併入時讀取失敗，該次掃描不算完成、下一分鐘重試；既有內容無法解析則不改寫。
  - **頻道與 leader**：送出前與更新狀態前都重新確認 leader（非 leader 不改狀態）；`trim_covered_call` 頻道關閉時該排程標記 `CANCELLED`、不推播；`notify()` 回 `False`（例如重啟前已送過、去重鍵已存在）時狀態仍照常前進。

### 2.16 BOXX 閒置現金歸集（第四層）

`plan_boxx_sweep`（`regime_allocation.py`）：總準備金足夠但 BOXX 本身低於配置下限時，以閒置現金補買 BOXX。令下限為 $f$、擔保現金為 $L$、可動用現金為 $C$、整份最低行動金額為 $m = \max(500,\ 1\% \times \text{NAV})$：

$$
A = \min\big(f \times \text{NAV} - L - V_{\text{BOXX}},\ C\big), \qquad n = \lfloor A / P_{\text{BOXX}} \rfloor, \qquad \text{Sweep} \iff A > 0 \;\wedge\; A \ge m \;\wedge\; n \ge 1
$$

超過下限的現金保留；下限 0% 時不歸集。任一輸入缺失或目標不可用一律不歸集。

- **觸發**：僅在輪動決策為 `NO_ACTION`（沒有指令、沒有 CC 受阻、非防守限定）時，於 10:00 ET 執行視窗內派發；前置條件與輪動卡完全相同（§2.26 的體制確認、資料新鮮度與帳本檢查）。
- **推播**：`push_engine_p2_watch`，卡片標題「BOXX 資金歸集」，去重鍵 `push_live_boxx_{uid}_{日期}`，靜默請求 `BOXX_SWEEP`；不認領主動額度，但寫入同日資金指令帳本。
- **忽略不重發**：上次歸集紀錄存於 `kv_cache` 鍵 `core_rotation_sweep_{uid}`（不在清理白名單內）。目標識別相同且未曾改變、BOXX 持股未變、建議股數的金額差小於最低行動金額時不重發。

### 2.17 體制 C 下游分派的數值（第四層）

分派的分支順序與條件見 §3.6；核心持倉門檻沿用 `CORE_HEDGE_MIN_SHARES` = 100 股（含）。各分支的配置說明固定指向核心配置目標「70% 核心（SPY 35% / QQQ 35%）+ BOXX 30%」（HY OAS 紅燈或逃生閥啟動時更高，以核心輪動卡為準）；非長期持有個股依核心輪動卡「① 出清個股」處理，長期持有部位沿用既有停損（結構失效者、通道 4、RS 龍頭零股除外；收到出場卡者依該卡執行）。任何分支都不含 `-3x` 的 NAV 區間：`minus3x_allowed` 恆為假、`minus3x_band_pct` 恆為 `None`，且每個分支的最後一行固定為「若仍持有 SQQQ／SPXU／SOXS，不得加碼，依既有 −3x 出場規則處理（最長 10 個交易日）」。

### 2.18 Tier 1 附加機制一：慢牛第一段豁免

`slow_bull_stage1_exempt`（`ch1_mechanisms.py`）。下列條件**全部**成立才豁免，任一輸入缺失或非有限即不成立：

- 動能 $W > 0$、$3D > 0$、$D > 0$；
- 現價 $>$ 個股 Gamma Flip；
- 目前 CallWall $>$ 前次 CallWall，且目前 CallWall $>$ 現價。

豁免成立時，牆距鎖由 1.5% 降為 `SLOW_BULL_EXEMPT_ROOM_PCT` = 1.0%，第一段 R/R 門檻由 1.50 降為 `SLOW_BULL_EXEMPT_MIN_RR` = 0.60。

**隔離規則**：只在第一段且非 `strict_mode` 時啟用；只改上述兩個門檻，其他鎖（共通否決、偽突破鎖、風險鎖、第一段動能含 65m、Flip、UOA）照常。回踩路徑仍使用常態 1.5% 空間下限；T+1 進場卡不套用豁免。只有「豁免成立且常態門檻本來會失敗」的 `ENTRY` 才標 `SLOW_BULL_EXEMPT`，否則為 `STANDARD`。

**數學註記**：風險下限為 $2\% \times S$，故 R/R $\ge 0.60$ 隱含空間 $\ge 1.2\%$，豁免的實際最小空間是 1.2% 而非 1.0%。同理，常態 R/R $\ge 1.50$ 已隱含空間 $\ge 3\%$，常態 1.5% 牆距鎖在第一段非綁定。

### 2.19 Tier 1 附加機制二：回踩舊 CallWall 限價區

`compute_retest`。只在第一、二段、否決原因**全部屬幾何類**（牆距、報酬 ≤ 0、R/R 不足，第二段另含現價未站上原牆）、即期釘住狀態非 `NOISE`／`UNKNOWN`、且非第一段 `strict_mode` 時嘗試。令 $P$ 為舊牆（第一段取放量突破事件的舊牆，第二段取原 CallWall）、$C$ 為 DTE ≥ 5 CallWall（§2.9.1，受 STO 上限封頂）、$A$ 為 $\text{ATR}_{15m}$。

前置條件（任一失敗即不出回踩卡）：
- 有放量突破旗標；$P$、$C$、$S$ 皆有效且 $C > P$、$C > S$；
- **深度接刀規則**：$(S - P)/S \le$ `RETEST_MAX_DEPTH_PCT` = 8%；
- $P$ 在 GEX profile 中且淨 GEX 為正（舊牆已翻為支撐）；
- ATR15 可用，且 $S \ge$ floor。

$$
\text{floor} = \text{自 } P \text{ 向下連續正 GEX 履約價的下緣}, \qquad L_{\text{fail}} = \text{floor} - 0.5A
$$
$$
\text{mid} = \frac{\text{floor} + P}{2}, \quad R_{\text{mid}} = \max(2.5A,\ 2\% \times \text{mid},\ \text{mid} - L_{\text{fail}}) \le 8\% \times \text{mid}, \quad \text{RR} = \frac{C - \text{mid}}{R_{\text{mid}}}
$$

R/R 門檻：第一段 `RETEST_STAGE1_MIN_RR` = 1.20，第二段 `RETEST_STAGE2_MIN_RR` = 2.20。判定：
- **`ENTRY`（`RETEST`）**：$\text{floor} \le S \le P$，且以現價重算的風險 $\max(2.5A,\ 2\% S,\ S - L_{\text{fail}}) \le 8\% S$、空間 $(C-S)/S \ge 1.5\%$、R/R 達門檻；停損、風險、R/R 取現價重算值。
- **`AMBUSH`（`WATCH`／`RETEST_AMBUSH`）**：$S > P$ 且以 mid 計的 R/R 達門檻。
- 其他：`NONE`，原因寫入備註，維持 `VETOED`。價格已在區內但即時條件不足時不退回 `AMBUSH`。

### 2.20 Tier 1 附加機制三：即期週選釘住雜訊

`classify_pin_noise`，輸入為 edge 的 `pin_noise`（[`../architecture/03_dual_service_and_proxy.md`](../architecture/03_dual_service_and_proxy.md) §2.6）。依下列順序判定：

| 順序 | 條件 | 狀態 |
| :--- | :--- | :--- |
| 1 | 非美東週四／週五 | `NOT_APPLICABLE` |
| 2 | 沒有分到期資料 | `UNKNOWN` |
| 3 | 資料日期非今日、時間缺時區或缺值、年齡 > 60 分鐘或超前現在逾 5 分鐘（含 payload 無法解析：沒有任何資料時間） | `UNKNOWN`（釘住資料過期） |
| 4 | `complete` 非 `true`（含 `weekly_expiries` 格式損壞） | `UNKNOWN` |
| 5 | edge 的 `call_wall` 與評估用 CallWall 不一致或任一缺值 | `UNKNOWN` |
| 6 | edge 月線到期日與 core 目標月線（本月或下月中第一個距今超過 2 天的月選日）不一致 | `UNKNOWN` |
| 7 | 沒有 DTE 0–2 的週選到期日 | `NOT_APPLICABLE` |
| 8 | OI 占比或 GEX 占比任一 $\ge$ `WEEKLY_PIN_NOISE_THRESHOLD` = 0.50 | `NOISE` |
| 9 | 兩個占比皆有值且低於門檻 | `CLEAN` |
| 10 | 其他（占比缺失） | `UNKNOWN` |

呼叫端沒有傳入判定時，週四／週五推定 `UNKNOWN`。釘住狀態**只在否決原因全屬幾何類時生效**：`NOISE` → `WATCH`（`PIN_NOISE`，阻擋追高）；`UNKNOWN` → 維持 `VETOED`，不出回踩／釘住卡（fail-closed）；`CLEAN`／`NOT_APPLICABLE` → 嘗試回踩。全部鎖通過時仍為 `ENTRY`，不因釘住狀態否決，只在 P1 卡附註。

**重估清單生命週期**（`push_engine_opex_reeval`，鍵為 `(mode, symbol, week_key)`，`week_key` 為該 ET 週週五）：出釘住卡前先寫入（寫入失敗則不出卡）→ `PENDING` → 當週最後交易日收盤後 `ARCHIVED` → 下週第一個交易日重估完成 `DONE`；逾期未完成 `EXPIRED`。重估階段會先補歸檔漏掉的週次。重估只比較常態門檻（空間 ≥ 1.5% 且 R/R ≥ 1.50），只寫日誌。

**目前清單只有影子樣本**：實際判定在 UOA 未接線前不會是釘住 `WATCH`，唯一的寫入來源是 §3.9 的影子評估（假設 UOA 通過，沒有出卡）。因此歸檔與重估列的 payload 帶 `shadow_assumption = "UOA_PASSED"`，label 附「（影子樣本：假設 UOA 通過）」。寫入使用 `INSERT OR IGNORE`，多使用者或多輪重複寫入不會產生重複列，也不會覆蓋 `ARCHIVED`／`DONE` 狀態。接上真實 UOA 來源時，來源標示必須改為逐項記錄。

### 2.21 多週期數值動能 `> 0` 對 `⚪ 解除`（`Release`）之不變性

在 `common.py::MomentumSnapshot`、`ch1_mechanisms.py::slow_bull_stage1_exempt`、`channel1_right_side.py`、`channel3_rs_leader.py` 與 `channel4_catalyst_rebound.py` 中，多週期動能檢核**嚴格以數值本身判定，絕不因日線擠壓狀態（`d_squeeze_status`）為 `"⚪ 解除"` 或 `"Release"` 而否決已轉正的數值動能**：

$$
\text{all\_positive}(f_1, \dots, f_k) \iff \forall f \in \{f_1,\dots,f_k\},\; M_f > 0
$$

- **Tier 1 第一段／慢牛豁免**：`all_positive("w", "d3", "m65")` 與嚴格 $D > 0$（不接受 $D = 0$；慢牛豁免亦同為 $W > 0 \wedge 3D > 0 \wedge D > 0$）；`slow_bull_stage1_exempt(..., squeeze_status=...)` 將 `squeeze_status` 保留為審計用顯式契約參數，不否定數值 $> 0$。
- **RS 龍頭零股鎖 1**：`all_positive("w", "d3", "d")`，完全獨立於 `d_squeeze_status`。
- **通道 4 日線催化動能（`d_catalyst_momentum_ok`，現僅供動態排序評分 `d_cat_ok` 使用，不再是准入條件；路徑 A 的准入判定見 §2.23）**：僅須滿足 $D > 0$、負軸收斂（$D < 0$ 且為 `Golden` 或 $D > D_{\text{prev}}$）；綠點（`d_green_dot`）**不是獨立條件**，只在 $D > 0$ 時才算數（已含於 $D > 0$），$D$ 缺失或 $\le 0$ 時，綠點本身不能使其合格（$D < 0$ 仍可經上述收斂條件合格）；若同時出現 `"⚪ 解除"`／`"Release"`，僅於 `notes` 附註豁免擠壓限制，不構成否決：

$$
\text{d\_catalyst\_momentum\_ok} \iff (D > 0) \;\vee\; \Big(D < 0 \wedge \big(\text{d\_color} = \text{Golden} \vee D > D_{\text{prev}}\big)\Big)
$$

### 2.22 STO Call 物理封頂 DTE 三分桶與兩階段 OI 驗證（`sto_cap.py`）

`sto_cap.py` 以純函式實作賣方買權（STO Call）物理封頂的 DTE 三分桶與兩階段驗證狀態機，避免短週期釘住或當沖換手誤封頂中線多頭空間。

1. **DTE 三分桶（`classify_sto_dte_bucket`）**（非負整數 $\text{DTE} \ge 0$；負數或布林值 fail-closed 拋出 `ValueError`）：

$$
\text{Bucket}(\text{DTE}) = \begin{cases}
\text{WEEKLY\_PIN\_NOISE}, & 0 \le \text{DTE} \le 2 \quad (\texttt{STO\_WEEKLY\_PIN\_MAX\_DTE} = 2) \\
\text{INTRAWEEK\_PRESSURE}, & 3 \le \text{DTE} \le 4 \quad (\texttt{STO\_INTRAWEEK\_MIN/MAX\_DTE} = 3 / 4) \\
\text{MIDTERM\_TWO\_STAGE}, & \text{DTE} \ge 5 \quad (\texttt{STO\_MIDTERM\_MIN\_DTE} = 5)
\end{cases}
$$

- `WEEKLY_PIN_NOISE`（0–2 DTE）與 `INTRAWEEK_PRESSURE`（3–4 DTE）不構成中線硬封頂、永不直接阻擋進場，並於當週最後交易日（週五）收盤後透過 `unlock_if_friday_close`／`unlock_weekly_sto_caps` 自動解鎖為 `CLEARED`。
- `MIDTERM_TWO_STAGE`（$\text{DTE} \ge 5$）於盤中初檢 `create_intraday_sto_cap` 一律先列為 `PROVISIONAL_CAP_WARNING`（盤中暫定封頂警示，不阻擋進場，僅可作為 P2 警示或 P1 註記）。**盤中 P2 警示卡現已實際推播**：確認期自選掃描偵測到當日新建立的 `PROVISIONAL_CAP_WARNING`（DTE $\ge 5$）時，經 `_emit_sto_cap_cards` 對觀察該標的的使用者推播 `[P2 盤中 STO 暫時壓制警示]`（頻道 `push_engine_p2_watch`、去重鍵 `push_live_sto_p2_{user_id}_{symbol}_{expiry}_{strike}_{date}`；不計額度、不改狀態、經靜默防火牆）；此卡只有 Tier 1 路徑（`channel = STO_CAP`）發出，其他通道不另發。**每日閘門次數**：每個（使用者、標的、到期日、履約價）在同一程序內每日最多過閘一次；一旦送出，即使 60 分鐘冷卻到期也不再重新評估。**冷卻鍵逐履約價**：P2 STO 卡的冷卻鍵為 `SYM|STO_CAP|<到期日>|<履約價>`（`SignalRequest.scope`；冷卻長度不變），故同標的的第二個履約價不會被第一個的冷卻吞掉，同一天同標的可能各發出一張 P2 STO 卡；其他請求的冷卻鍵仍為 `SYM|CHANNEL`，舊的 `SYM|STO_CAP` 列最多 60 分鐘後自然過期。`_emit_sto_cap_cards` 發送失敗只記錄、不再跳過該標的的 Tier 1 評估。

2. **兩階段驗證狀態機（`DTE >= 5`）**：
   - **階段 2a（盤後 16:15 ET，`review_sto_cap_post_market`）**：檢驗當日收盤後該合約方向是否仍為 STO（`post_market_is_sto`）：`False`（反轉為 BTO）→ `CLEARED`；`True`（維持 STO）→ `PENDING_NEXT_DAY_OI`；`None`（資料缺失）→ 維持 `PROVISIONAL_CAP_WARNING`（不升級阻擋）。盤後判定所用的 `uoa_{SYM}` 快照僅接受同一美東交易日寫入者；前一交易日或寫入時間未知的快照一律忽略，改由期權鏈判定該合約方向；期權鏈也取不到時才是 `None`。
   - **階段 2b（次日開盤前 08:45 ET，`verify_sto_cap_next_day_oi`）**：於 `PENDING_NEXT_DAY_OI` 狀態下讀取次日開盤前 OI（`next_day_oi`），計算隔夜增倉量 $\Delta\text{OI} = \text{next\_day\_oi} - \text{prev\_day\_oi}$，並與門檻比較：

$$
\Delta\text{OI} + \varepsilon \ge \max\!\big(\text{STO\_CAP\_MIN\_OI\_DELTA},\; \text{STO\_CAP\_MIN\_OI\_RATIO} \times V_{\text{STO}}\big) = \max\!\big(500,\; 0.25 \times V_{\text{STO}}\big)
$$

   - 達門檻且 `post_market_is_sto is True` → 升級為 **`CONFIRMED_HARD_CAP`**（`is_hard_cap = True`）；若次日 OI 缺失、未達門檻（多為平倉或當沖換手）或盤後非 STO → 降回 **`CLEARED`**。
   - **有效硬封頂選取（`effective_confirmed_sto_cap`）**：在 Tier 1／RS 龍頭零股／通道 4 天花板計算中，僅取所有現價上方（`strike > spot`）之 `CONFIRMED_HARD_CAP` 最低履約價（同價取較近到期日）；其餘五種非硬封頂狀態僅寫入卡片註記，絕不參與封頂。

### 2.23 通道 4：催化反彈與短線雙週期反轉共振戰術零股（`channel4_catalyst_rebound.py`）

通道 4 專門捕捉高勝率短線戰術零股機會，支援三條准入路徑：**路徑 A（日線動能）**、**路徑 B（短線雙週期反轉共振）**（皆記為 `entry_kind = "CH4_DUAL_RESONANCE"`）與**路徑 C（財報後 PEAD 高價龍頭零股，`entry_kind = "CH4_PEAD"`，見本節第 6 點）**；嚴格以戰術零股、緊停損、依路徑而定的保本卡觸發（`+2.5%`，基準組路徑 A 為 `+3.0%`；卡片不鎖定，鎖定僅來自已登記 STOP）與 T+3 快進快出為紀律，最多同時持有 `CH4_MAX_ACTIVE = 1` 檔。原「催化反彈」路徑已併入路徑 A，可驗證催化劑僅作標註、不再是准入條件。每筆評估與持倉都帶 `ch4_path`（`A`／`B`／`C`，BLOCKED、現價或 NAV 無效（最早的資料否決）、或路徑 A／B 皆不成立時為 `None`；其餘否決（含其他資料否決）保留已判定的 `A`／`B`，路徑 C 的 `VETOED`／`ENTRY` 恆為 `C`、BLOCKED 為 `None`）。

1. **前置體制、VTS、MDD 與總經閘門（`BLOCKED`）**：
   - **體制與 VTS 限制**：體制 A 與體制 B 淺負（$-1.0\% \le \text{buffer} < 0\%$）在 `VTS <= 1.00` 且 MDD 健康時開放全額零股（`allow_channel4 = True`）；體制 B 深負（`< -1.0%`、未達 C）在 `VTS <= 1.00` 且 MDD 健康時開放**減半零股額度**（`ch4_reduced_sizing = True`，名目 $\le 4.0\%$ NAV、單筆風險 $\le 0.20\%$ NAV）；若 `VTS > 1.00`（期限結構倒掛）或 VTS 未知（fail-closed）則於任一體制皆封鎖新倉（深負 B 與 `VTS > 1.00` 不強平既有部位）；體制 C、MDD 黃／紅燈或 30 日 MDD $\le -6.5\%$ 封鎖新倉並觸發既有部位立即 P0 清倉（§2.4）。
   - **已持倉上限**：已有 `ch4_active_ticker`（$\ge 1$ 檔）即 `BLOCKED`。
   - **總經 Tier-1 縮窗豁免**：經 `evaluate_ch4_macro_blackout` 檢核，T-8h～T+30m 絕對封鎖，T-48h～T-8h 須通過 4 項條件方放行並紀錄尾盤強平截止時間（§2.6）。

2. **准入路徑（A／B／C）與四道硬鎖（`VETOED` 累積原因；路徑 A／B 由 `evaluate_channel4`，路徑 C 由 `evaluate_channel4_path_c`）**：
   - **路徑 B 短線雙週期反轉共振（`entry_kind = "CH4_DUAL_RESONANCE"`）**：$m_{65} > 0$ 且 $m_{15} > 0$（並搭配下方共通微結構 `spot > stock_gamma_flip` 與 `spot >= session_vwap`），**豁免 `W / 3D` 負值**。**路徑 A、B 皆成立時取路徑 B（B 優先）**。
   - **路徑 A 日線動能（`entry_kind = "CH4_DUAL_RESONANCE"`）**：路徑 B 不成立時，若日線動能合格、$m_{15} > 0$ 且 $S \ge \text{session\_vwap}$ 即准入（判定為 `entry_geometry.ch4_momentum_paths` 之 `path_a`）。**日線動能合格**＝$D > 0$（含綠點，綠點只在 $D > 0$ 時有效），或 $D < 0$ 且動能顏色為 `Golden`（金色）或 $D$ 較前值 `d_prev` 收斂上升；$D$ 為 0、缺失或非有限值一律不合格；不需 $m_{65} > 0$、不需催化劑。**正式環境現況**：`d_prev` 未被填入，因此 $D < 0$ 時只有 `Golden` 色能放行路徑 A；綠點則依核可決定須 $D > 0$。評估備註註明由路徑 A 放行（備註與鎖 1 未過的原因文字仍以「D > 0、綠點或由負收斂轉強」描述，字面上把綠點列為獨立條件；通道 4 模組文件字串與路徑 A 的 ENTRY 原因文字同樣沿用此舊措辭；實際判定以上述規則為準，綠點只在 $D > 0$ 時有效），P1 卡合規行標示「日線動能（路徑 A）」。其他所有鎖（VTS、Flip、VWAP、Max Pain、財報、GEX 年齡、停損寬度、R/R、空間、停損鎖、單日額度）與檢核順序不變。
   - **催化劑僅作標註**：`CatalystEvidence` 有效時，評估 notes 加註命中項目（Tier-1 投行升評／重大商業合約／DDP 雙重命中），但**不作為准入條件**；日線擠壓狀態為解除（`⚪ 解除`／`Release`）時，路徑 A 的備註註明通道 4 豁免擠壓限制。
   - **第一道目標牆盈虧比（路徑 A／B／C 皆適用）**：鎖 3 另要求至第一道有效目標牆 $W_{\text{ceil}}$ 之實算盈虧比達標：
     $$\text{R/R} = \frac{W_{\text{ceil}} - S}{S - \text{Stop}} \ge 1.00 - \varepsilon \quad (\texttt{CH4\_DUAL\_RESONANCE\_MIN\_RR = 1.0})$$
   - **鎖 2（共通微結構與 VWAP）**：現價 $S >$ 個股 Gamma Flip（`(+) LONG_GAMMA`）、15 分鐘動能 $m_{15} > 0$、且現價站上當日 VWAP（$S \ge \text{session\_vwap} - \varepsilon$）。
   - **鎖 3（有效天花板空間與價基 Max Pain 偏離）**：有效天花板 $W_{\text{ceil}} = \min(\text{CallWall}_{\text{DTE}\ge5},\ \text{CONFIRMED\_HARD\_CAP})$（§2.9.1），要求：
     $$\text{room\%} = \frac{W_{\text{ceil}} - S}{S} \times 100\% \ge 2.0\% - \varepsilon \quad (\texttt{CH4\_MIN\_ROOM\_PCT})$$
     並由 `evaluate_common_vetoes("CH4", ...)` 檢核財報 **0–3 個美東日曆日（≈ 72 小時，`CH4_EARNINGS_LOCK_DAYS = 3`；僅通道 4，Tier 1／第 0 段探針／RS 龍頭零股維持 0–2 日）**隔離、資料新鮮度（GEX 年齡 $\le 30$ 分、非快取、15m 可用）與**以現價為分母**之 Max Pain 偏離上限：
     $$\frac{S - \text{MP}}{S} \times 100\% \le \text{Limit}_{\text{MP}} + \varepsilon, \qquad \text{Limit}_{\text{MP}} = \begin{cases} 22.0\% & S \le 1.12 \times L_{20} \\ 18.0\% & \text{其他（含 } L_{20} \text{ 缺值）} \end{cases}$$
     路徑 A／B／C 皆另須通過上述 $\text{R/R} \ge 1.00\text{x}$ 檢核。
   - **鎖 4（零股紀律禁令）**：通道 4 評估結果固定輸出 `allow_covered_call = False`、`allow_inverse_3x = False`，嚴禁開立 Covered Call（`exits_hedge_cc.evaluate_cc_sell`）或買入 −3x 反向槓桿 ETF（`dispatch_regime_c`、`margin_defense`、`regime_hedge_sizing`）。

3. **停損計算（Tick 量化）與 3-min 零股倉位公式**：
   以 `Decimal` 精確計算原始停損距離並以 `ROUND_HALF_UP` 量化至 `US $0.01` Tick；$L_{\text{inv}}$ 為現價下方之 `near_pos_gex_invalidation_line`（無效或不低於 $S$ 則不納入）：

$$
d_{\text{raw}} = \max\!\big(1.5 \times \text{ATR}_{15m},\; 2.5\% \times S,\; S - L_{\text{inv}}\big)
$$

   - 若 $d_{\text{raw}} > 8.5\% \times S + 10^{-9}$（`CH4_STOP_MAX_PCT = 8.5`，定義於 `common.py`），放棄訊號（`VETOED`）。停損寬度落在 6.0%–8.5% 之間者仍可進場，但每股風險 $S - \text{Stop}$ 變大，經下列風險預算項使買入股數 $n$ 縮小。
   - 否則取 $d_q = \text{round}_{0.01}(d_{\text{raw}})$，$\text{Stop} = \text{round}(S - d_q, 2)$，每股實算風險 $R = S - \text{Stop}$；並於 `$0.01` 量化後再次檢核 $R \le 8.5\% \times S + 10^{-9}$，若進位推升停損寬度嚴格超過 `8.5%` 仍放棄訊號（`VETOED`）。
   - 結合跨通道可用權益預算 $\text{Budget}_{\text{avail}}$（衛星權益上限，不含 SPY／QQQ：體制 A $\le 60\%$ NAV、體制 B 含通道 4 $\le 25\%$ NAV；BOXX 下限不在此檢核，由 `fund_entry` 依配置目標把關，§2.26），並依 `regime.ch4_reduced_sizing` 決定有效上限（體制 A／淺負 B 採 `profile`；深負 B `VTS <= 1.00` 時取 `min(profile.ch4_max_nominal_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)` = `4.0%` 與 `min(profile.ch4_max_loss_pct_nav, CH4_DEEP_B_MAX_LOSS_PCT_NAV)` = `0.20%`）：

$$
\text{NominalCap} = \min\!\big(\text{eff\_nominal\_pct} \times \text{NAV},\; \text{Budget}_{\text{avail}}\big), \qquad \text{RiskBudget} = \text{eff\_loss\_pct} \times \text{NAV}
$$

$$
n = \left\lfloor \min\!\left(\frac{\text{NominalCap}}{S},\; \frac{\text{RiskBudget}}{S - \text{Stop}}\right) \right\rfloor
$$

   其中基準組全額為 `CH4_MAX_NOMINAL_PCT = 6.0`、`CH4_MAX_LOSS_PCT_NAV = 0.30`；深負 B 減半為 `CH4_DEEP_B_MAX_NOMINAL_PCT = 4.0`、`CH4_DEEP_B_MAX_LOSS_PCT_NAV = 0.20`。若 $n < 1$ 或 $S \le \text{Stop}$ 即放棄訊號（`abandoned = True`，`VETOED`）。$n$ 與停損為原通道值，出卡股數與最終停損見 §2.27。實際持股非 0 或持股未知的標的，通道 4 一律不出卡（不重複建倉、不攤平）。
   - **路徑 C 的停損**另外取較緊者，見本節第 6 點。
   - **−15% 跳空損失（資訊揭露）**：以最終股數 $n$ 計，$\text{GapLoss\%} = n \times S \times 15\% / \text{NAV}$（`CH4_GAP_SHOCK_PCT = 15.0`，`common.py::gap_shock_loss_pct_of_nav`），寫入決策 notes 與 P1 卡；不影響股數，僅供總經前夕保留例外（見 §2.6）與使用者判讀。

4. **持倉出場與管理紀律（`exits_positions.py` + `silence_gate.py`）**：
   - **保本鎖定（`evaluate_ch4_breakeven_lock` → `CH4_ACTION_BREAKEVEN_LOCK`, P0）**：觸發浮盈依進場路徑而定（`common.ch4_breakeven_trigger_pct(path, profile)`）：**路徑 A 且當下進場參數組為基準組（`CONSERVATIVE`）為 `+3.0%`（`CH4_PATH_A_CONSERVATIVE_BREAKEVEN_PCT`）**；路徑 B、路徑 C（`CH4_PATH_C_BREAKEVEN_PCT = 2.5`）、擴張組各路徑，以及**路徑未知（舊持倉或缺 `ch4_path`）一律 `+2.5%`**（`CH4_BREAKEVEN_TRIGGER_GAIN_PCT = 2.5`，與兩組 `ch4_breakeven_trigger_gain_pct = 2.5` 一致）。出場規則採**檢核當下**的參數組，而非進場當時的參數組，因此模式切換後，日後出場判定的門檻可能與進場時不同。P1 進場私訊**不顯示**保本百分比；路徑 A 的評估診斷備註（`notes`）寫為「浮盈 +X% 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖（保本門檻依出場檢查當下的模式判定）」，其中 X 取自進場當下的參數組。進場當下的門檻不入庫（若要存入需遷移，待使用者決定）。帳面浮盈達標或現價觸及第一道 CallWall（且現價嚴格高於保本目標）時（第一道 CallWall＝現行牆位：edge CallWall、缺值時退用進場記錄的 `breakout_wall`；僅靠它不會觸發、但觸牆即會上移時，另載入進場價上方的 DTE ≥ 5 CallWall，較現行牆位近才採用並在卡片原因列註明基準；缺值或紙牆沿用現行牆位，保護只增不減），建議將 `STOP MARKET` 上移至 $\text{round}(\text{Entry} \times 1.002, 2)$（`CH4_BREAKEVEN_LOCK_MULT = 1.002`，即 `+0.2%`）；既有停損已達標則不重複觸發。**必要條件（`breakeven_gate.can_move_breakeven_stop`）**：上述觸發（百分比或 CallWall）成立後，另須浮盈 $\ge 1R$（$R = \text{avg\_cost} - $ **進場卡的初始停損**，不取之後上移過的登記停損）**或** $\ge 1.0 \times \text{ATR(1D)}$，任一可用項達標即可；兩項皆缺（無進場卡、讀取失敗、無停損、$R \le 0$、ATR 抓取逾時或失敗）一律不提示，維持初始停損且不寫 `breakeven_notified_date`，下一輪再判定。本條件只會讓提示比原觸發更晚；允許時卡片原因列附達標依據，備註「上移後即符合浮盈金字塔加碼條件 1」。進場卡與 ATR 僅在浮盈為正且尚未通知時讀取。**保本卡每個持倉只送一張**（`breakeven_notified_date`）。**鎖定狀態不再由送卡決定**：持倉同步（§3.8.1）只在使用者已登記一張有效的保護性 STOP 委託，且停損價 $\ge \text{round}(\text{avg\_cost} \times 1.002, 2)$ 時才把 `breakeven_locked` 設為真；沒有登記 STOP 委託則持倉不算保本鎖定（T+3／T+4 時間停損與總經前夕清倉規則仍適用），保本卡照送一次但不鎖定。P0 卡使用 `CH4_ACTION_BREAKEVEN_LOCK` 專屬中繼資料（`_CH4_P0_ACTION_META`，標題「通道 4 保本鎖定」，預設紅字提示浮盈達標且達 +1R 或 1.0×ATR(1D) 後將 `STOP MARKET` 上移至 `+0.2%` 保本鎖定價）。
   - **T+3 時間停損（`evaluate_ch4_time_stop` → `CH4_ACTION_TIME_STOP`, P0）**：持有交易日數 $\ge 3$（`CH4_MAX_HOLD_TRADING_DAYS = 3`），且未突破上方阻力（`broke_resistance = False`）且未鎖定保本停損（`breakeven_locked = False`）時，盤後寫入 `ACTION_CH4_TIME_STOP`（`schedule_next_day = True`），於次交易日 `09:55 ET` 提醒、`10:00–10:15 ET`（冬令 `23:00–23:15`／夏令 `22:00–22:15 UTC+8`）清倉轉泊 BOXX。
   - **體制 C / MDD 強制清倉（`evaluate_ch4_regime_or_mdd_exit` → `LIQUIDATE_CH4`, P0）**：體制 C、MDD 黃／紅燈或 30 日 MDD $\le -6.5\%$ 立即觸發 P0 清倉轉泊 BOXX；體制 B 深負且 MDD 健康時免強平。強平、T+3 時間停損與總經尾盤平倉卡的「先平倉 Covered Call」提醒、送達確認與重試見 §2.14。
   - **總經前夕可執行尾盤平倉（`evaluate_ch4_macro_overnight_flatten` → `CH4_MACRO_FLATTEN`, P0）**：見 §2.6。

5. **高價龍頭跨通道銜接、轉正邊界與動態排序（`capital_guard.py`, `channel4_catalyst_rebound.py`）**：
   - **高價龍頭定義（`is_high_price_leader`）**：$S > \$450.0 + \varepsilon$（`HIGH_PRICE_LEADER_USD = 450.0`）。
   - **跨通道銜接加權**：高價龍頭且具月選 BTO Call（`DTE >= 14`，`CH4_BRIDGE_BTO_MIN_DTE = 14` 或 `has_monthly_bto_call_dte14 = True`）者，P1 卡標註 `[高價龍頭跨通道銜接]` 並於排序額外加 `CH4_HIGH_PRICE_BRIDGE_BONUS = 25.0` 分。
   - **轉正併入 Tier 1 邊界（`can_merge_ch4_into_ch1`）**：百股佔 NAV 超過呼叫端傳入的單一個股上限（`single_name_cap_pct`，§2.27；缺值或無效亦同）者**嚴禁**轉正併入 Tier 1（維持通道 4 獨立運轉）；其餘須同時符合體制 A、$W > 0$、$3D > 0$ 且現價 $>$ 持倉均價，方允許併入。此函式目前沒有生產端呼叫者。
   - **動態排序評分（`score_ch4_candidate`、`rank_ch4_candidates`）**：
     $$\text{Base}_{\text{CH4}} = 10 N_{\text{cat}} + 15\,\mathbb{I}(\text{d\_cat\_ok}) + 5\,\mathbb{I}(\text{green\_dot}) + 5\,\mathbb{I}(\text{d\_expanding}) + 10\,\mathbb{I}(m_{15}>0) + 2\,\operatorname{clip}(\text{room\%},0,10) + \text{RVOL}_{\text{bonus}}$$
     其中 $\text{RVOL}_{\text{bonus}} = \operatorname{clip}\!\big(5(\text{RVOL}_{15m} - 1.0),\ 0,\ 10\big) \cdot \mathbb{I}(\text{RVOL}_{15m} \ge 1.2)$，總分 $\text{Score}_{\text{CH4}} = \text{Base}_{\text{CH4}} + 25.0 \cdot \mathbb{I}(\text{Bridge})$，同分依代號字母序排列。`d_cat_ok` 採上述新規則，因此「綠點且 $D$ 缺失（`None`／非有限值）」的標的，`d_cat_ok` 的 +15 不再成立，只剩綠點本身的 +5（原為 +20）；已知 $D \le 0$ 者原本就不因綠點合格。`score_ch4_candidate`／`rank_ch4_candidates` 目前**沒有任何生產端呼叫者**（`git grep` 僅見定義、匯出與測試）。

6. **路徑 C：財報後 PEAD 高價龍頭零股（`evaluate_channel4_path_c`、`entry_kind = "CH4_PEAD"`、P1 卡標示「財報後 PEAD 零股（路徑 C）」）**：

   - **接線與時間窗**：由 Tier 1 確認期自選掃描（`_ch4_entry_eval`，§3.9）呼叫，**僅在現價 $> \$450$（`CH4_PATH_C_MIN_PRICE`）時先評估路徑 C**，其 `ENTRY` 取代路徑 A／B，否則（含載入失敗、未准入）照舊評估路徑 A／B；執行於既有確認期 11:30–15:20 ET 內，**不新增時間窗**。純函式另有衍生門檻：開盤後至少 `CH4_PATH_C_MIN_MINUTES_AFTER_OPEN = 75` 分鐘，即 **10:45 ET**（09:30 + 75 分，冬令 23:45／夏令 22:45 UTC+8）之前 `BLOCKED`；此門檻由 75 分鐘推得，在確認期內恆成立，不改動任何時間窗。
   - **前置與實務含意**：路徑 C 排在 A／B 預檢之後（現價 $>$ 個股 Flip、路徑 A 或 B 動能成立、現價 $\ge$ VWAP、使用者未持有通道 4），且自身要求 $m_{65} > 0$ 與 $m_{15} > 0$ 同時成立，因此實際上與路徑 B 一樣要求 65m $> 0$、15m $> 0$、現價 $\ge$ VWAP。體制、MDD 強平門檻與單檔上限等共用阻擋閘門與路徑 A／B 相同（`_ch4_blocked_reasons`）。
   - **條件**（缺值一律否決；數值須為有限值）：

| 條件 | 規則 | 常數 |
| :--- | :--- | :--- |
| 價格 | 現價 $> \$450$ | `CH4_PATH_C_MIN_PRICE = 450.0` |
| 財報 T0 | 距 T0 的 NYSE 交易日數 $0 \le d \le 3$（T0 當日為 0）；未知或逾期否決 | `CH4_PATH_C_MAX_DAYS_SINCE_T0 = 3` |
| T0 跳空 | 3.0% $\le$ 跳空 $\le$ 12.0% | `CH4_PATH_C_GAP_MIN_PCT`／`CH4_PATH_C_GAP_MAX_PCT` |
| 催化分級 | 實質雙 beat（EPS 與營收預期差皆 $> 0$）**且**上修指引 | — |
| 正 Gamma | 現價 $>$ 個股 Gamma Flip（缺失即資料否決） | — |
| 波動率 | IV crush $\ge 20\%$ **或** IVR $< 60$（缺值不得放行） | `CH4_PATH_C_MIN_IV_CRUSH_PCT = 20.0`／`CH4_PATH_C_MAX_IVR = 60.0` |
| 新 UOA | 狀態必須已知；若存在新 CALL BTO 異常流，最短 DTE $\ge 14$ 天 | `CH4_PATH_C_MIN_UOA_DTE = 14` |
| VWAP／ORB | 現價 $\ge$ 當日 VWAP；現價 $\ge$ 開盤 60 分鐘高點（ORB60）；$d \ge 1$ 時現價 $\ge$ T0 實體中點 | — |
| 動能 | $m_{65} > 0$ 且 $m_{15} > 0$ | — |
| 量能 | 15 分鐘 RVOL $\ge 1.3$ | `CH4_PATH_C_MIN_RVOL_15M = 1.3` |
| 空間與 R/R | 有效天花板＝DTE ≥ 5 CallWall（§2.9.1，須高於現價）與確認的 STO 硬封頂取小；空間 $\ge 2.5\%$；至天花板 R/R $\ge 1.00$ | `CH4_PATH_C_MIN_ROOM_PCT = 2.5`／`CH4_PATH_C_MIN_RR = 1.0` |
| 資料品質 | 非快取、GEX 年齡 $\le 30$ 分、15m 微觀資料可用；**財報隔離不適用於路徑 C** | — |
| Max Pain | 價基偏離：$d \le 1$ 上限 20.0%，$d \ge 2$ 為 18.0%（不套用 20 日低點放寬）；進場卡顯示實際套用值 | `CH4_PATH_C_MAX_PAIN_EARLY_PCT = 20.0`／`CH4_MAX_PAIN_MAX_DEVIATION_PCT = 18.0` |

   - **停損公式**：先算路徑 A／B 的一般停損 $\text{Stop}_{\text{norm}} = S - \text{round}_{0.01}\big(\max(1.5\,\text{ATR}_{15m},\ 2.5\%\,S,\ S - L_{\text{inv}})\big)$，再取較緊者：

$$
\text{Stop}_C = \max\big(\text{Stop}_{\text{norm}},\ \text{round}_{0.01}(\text{VWAP} - 0.5 \times \text{ATR}_{15m})\big) \qquad (\texttt{CH4\_PATH\_C\_VWAP\_ATR\_MULT = 0.5})
$$

     停損寬度仍須 $\le 8.5\%$（`CH4_STOP_MAX_PCT`），超過放棄；$T+0$ 超標時僅在 notes 註記「T+0 停損超標：本日放棄，T+1 起依當時價位重新評估（無專屬追蹤）」。股數、名目與風險上限、−15% 跳空揭露與零股禁 CC／−3x 與路徑 A／B 相同。
   - **保本卡觸發**：浮盈 $+2.5\%$（`CH4_PATH_C_BREAKEVEN_PCT`）且達 +1R 或 $1.0 \times$ ATR(1D)（不鎖定，見第 4 點）。
   - **資料對映（`services/push_engine_ch4_pathc_inputs.py::load_path_c_market_data`，唯讀、永不拋例外、缺口記於 `data_gaps`）**：
     - T0 與天數：`earnings_surprise` 中 `status = 'PROCESSED'` 的最新一列；`BMO` 取公告日、`AMC` 取公告日之後的下一個 NYSE 交易日，`UNKNOWN` 或無法解析即缺值。
     - 雙 beat：同列的 `eps_surprise_pct` 與 `revenue_surprise_pct` 皆 $> 0$；上修指引：同期 `guidance_extraction.tone_delta_score` $> 0$。
     - T0 跳空與 T0 實體中點：日線（近 1 個月）T0 開盤相對前一交易日收盤的百分比；實體中點為 $d \ge 1$ 時 T0 開收盤均值。
     - ORB60：今日 15 分 K 的 09:30／09:45／10:00／10:15 四根最高價之最大值，缺任一根即缺值。
     - IV crush：`historical_iv` 中 T0 之前最近一筆 `iv`（iv_pre）與日期 $\ge$ T0 的最近一筆（iv_now），$(iv_{pre} - iv_{now}) / iv_{pre} \times 100$。
     - RVOL：最近一根已確認 15 分 K 的成交量 ÷ 該時段歷史均量，且須為今日的 K 棒。
     - 新 UOA：`uoa_{SYM}` 快取中的新 CALL BTO 異常流（是否存在與最短 DTE）；`parse_new_uoa` 的記錄選取方式與 runner 的 `_extract_sto_candidates` 相同（頂層為清單或已辨識清單鍵內都只計入 dict 項目；沒有 dict 項目且頂層帶 `strike` 時，以該單筆記錄為候選），再另外要求 CALL＋BTO 與可解析且未過期的到期日。
     - 排除週選之 CallWall：快照的 `pin.ex_weekly_call_wall`。載入器仍讀取並在缺值時記 `data_gaps`，但推播引擎的天花板改用 DTE ≥ 5 CallWall（`use_room_wall`），不再以它判定。
   - **一律 fail-closed 的輸入限制**：(1) 沒有新鮮的 `uoa_{SYM}` 快取則 `has_new_uoa = None`，路徑 C 被否決；(2) `ivr` 目前**恆為 `None`**，因此 IV crush 一腿必須通過；(3) `iv_now` 需要 `historical_iv` 有日期 $\ge$ T0 的列，若該表在收盤後才寫入，$T+0$ 可能因缺值被否決；(4) 總經閘門不傳入縮窗豁免所需的輸入（`exemption = None`），因此 Tier-1 事件 T-48h～T-8h 的縮窗豁免不會成立，該區間視同封鎖（T-8h～T+30m 本即絕對封鎖）；(5) 路徑 C 的否決原因**只寫入 log**（含資料缺口），不產生卡片、不進診斷 payload；同一（交易日、標的、狀態、否決原因集合、資料缺口）在同一程序內只記一次 INFO，重複者降為 DEBUG（因此「新 UOA 快取缺失」等缺口仍可觀察）。T0 未知或逾 T+3 時略過日線、15 分 K 與 RVOL 的外部抓取。

**與日線 8／21 EMA 出場的關係**：CH4 持倉（生效層級 `TIER1_ATTACK`）另適用 §2.14 的 Tier 1 EMA 出場。盤後節點先跑通道 4 檢核（T+3／10MA）再跑 EMA 檢核：次日 `CH4_TIME_STOP` 的 P0 已送達時不再出 EMA 卡；排程存在但 P0 未送達時送 EMA P0、不新增第二列排程。10MA 移動止盈卡維持不變，同日若另有 Tier 1 21 EMA 全數出清卡，以出清卡為準。

### 2.24 雙模式 regime profile（基準／擴張）

`market_analysis/regime_profile.py` 把一部分風控與倉位參數整理成兩組：**基準**（`CONSERVATIVE`）與**擴張**（`AGGRESSIVE`）。本文其他章節、模組常數與 §4 常數表列的數值都是**基準組**；只有本節列出的欄位會隨參數組改變。兩組逐欄數值見 §4 的「體制參數組欄位」表。

#### 使用者設定

擴張組由使用者個人模式決定，沒有全域旗標：

- **個人模式** `user_settings.regime_profile_mode_choice`（遷移 `v112`；程式鍵名仍為 `regime_profile_mode`）：`/settings` 的「🧭 體制風控模式」，選項為「自動切換（預設）」（`AUTO_SWITCH`）與「固定保守」（`LOCKED_CONSERVATIVE`）。`NULL`、未知值與查無設定列一律視為自動切換，只有明確選擇固定保守才停用。自動切換在市況達標時會改用擴張組（積極）紅線。讀取失敗時新進場用基準組，收盤作業不推進選擇器。`v105` 的舊欄位 `regime_profile_mode` 保留但不再讀寫。

#### 卡片標題的模式標籤

推播卡片標題以 `profile_mode_label` 加上前綴：基準組為 `[保守模式 10.0%]`、擴張組為 `[積極模式 16.0%]`（百分比取各組 `mdd_design_target_dd` 的絕對值，10.0%／16.0% 為設計目標，非保證）。取值規則（切換機制本身**未更動**）：**P0 卡用守門參數組，P1／P2 卡用進場參數組**。標籤由 `_gate_and_record` 加在引擎放行的每張卡上（P0／P1／P2，含通道 4 P0 卡、持倉出場卡、體制 C 卡與多頭停損觸價卡），另加在各排程卡（−3x 清倉提醒／執行、CC 平倉預告／執行為守門組；T+1 准入卡為進場組）。**T+1 准入卡的標籤**與該卡股數換算所用的參數組完全相同（`build_t1_user_card_with_account` 回傳 `(card, snapshot, profile)`，每張卡只讀取一次進場參數組，不再另讀第二次，也不再有第二次讀取的失敗記錄；`_load_entry_profile` 在讀取不成功或不明時回傳基準組，此時標籤即為保守標籤）。**排程卡**（`Minus3xLiveSchedulerCog`、`CcCloseSchedulerCog`）在最後一次 leader 重新確認之前先解析標籤，確認與 `notify` 之間沒有 `await`；`Minus3xLiveSchedulerCog._send_gap` 送出前亦重新確認 leader，失聯時回傳 `False`（視為未完成、下一輪重試）。所有引擎閘門卡與排程卡的標籤讀取失敗或查無一律退回保守標籤（`_gate_and_record` 內記錄「解析模式標籤失敗，以保守模式標示」），**不阻擋卡片送出**；重複套用不會疊加前綴。

`/settings` 顯示例：「設定：自動切換（預設）／目前生效：基準（原因：體制 B）（依最近一次收盤評估）」。降檔遲滯期間改為分列「進場」與「MDD 門檻」兩段。此設定與「⚖️ 風險偏好」（`risk_appetite`，TP1 減碼與衛星預算）無關。

#### 兩種生效參數組

- **進場參數組（entry）**：段位股數、槽位、通道 4 出場參數等。出卡當下須同時符合：收盤持久化的 `entry_profile` 為擴張、模式為自動切換、即時體制為 A、即時積極權益解鎖 `unlock_aggressive_equity` 為真（缺值視為未解鎖，不再退回 CC 開倉開關 `unlock_full_cc`）；否則立即用基準組。
- **守門參數組（guard）**：MDD 黃燈、紅燈（同時是再武裝線）與通道 4 的 MDD 強平門檻。只看持久化的 `guard_profile`，不看模式與即時體制。

#### 收盤選擇器（16:15 ET）

選擇器只在 NYSE 交易日的 MDD 收盤判定中推進，狀態存於 `regime_profile_state`。收盤任務涵蓋的使用者是「目前有部位」或「已有 `mdd_guard_state` 列」者（不是所有註冊使用者）；每位先以**上一次持久化**的守門參數組判定 MDD，之後才更新選擇器，新的參數組自下一次評估起生效。

令 $b$ 為 SPX 緩衝（§2.1）、$dd$ 為收盤 30D 回撤：

$$
\text{Maintain} \iff \text{自動切換} \wedge \text{體制} = A \wedge b > 1.0\% \wedge \text{unlock\_aggressive\_equity} \wedge \text{燈號} \in \{\text{NORMAL}, \text{YELLOW\_COOLDOWN}\}
$$

$$
\text{UpgradeDay} \iff \text{Maintain} \wedge \text{燈號} = \text{NORMAL} \wedge dd > \text{目前守門參數組的黃燈線}
$$

- **升檔**：連續 `UPGRADE_DEBOUNCE_EOD_COUNT` = 3 個交易日收盤都符合 `UpgradeDay` 才升為擴張。任一日不符即歸零；漏掉一個交易日的觀測則從 1 重算；同一日重送不重複計數；非交易日不更新選擇器。
- **維持**：已是擴張組時只需 `Maintain`，因此黃燈不會讓進場參數組降回基準（改用擴張組的黃燈股數與槽位）。
- **降檔**：`Maintain` 任一項不成立（含紅燈、燈號未知）即在該次收盤降回基準。自動切換使用者的體制觀測失敗或逾時（60 秒）視為未知，同樣立即降檔。
- **降檔遲滯**：原守門參數組為擴張時，即使進場已降回基準，MDD 門檻仍維持擴張組，直到某次收盤 $dd > -6.5\%$ **且**不在紅燈鎖定中。當日缺回撤讀值也維持遲滯。目的是避免回撤落在 −9.0%～−14.0% 時，因換成較緊的紅燈線而立即觸發清倉。
- 固定保守使用者的收盤任務仍讀寫 `regime_profile_state`（降檔遲滯需要）；本輪沒有任何使用者為自動切換時，選擇器不抓體制資料。

```mermaid
stateDiagram-v2
    [*] --> BASE
    BASE: 進場=基準／守門=基準
    EXP: 進場=擴張／守門=擴張
    HOLD: 進場=基準／守門=擴張（降檔遲滯）
    BASE --> EXP: 連續 3 個交易日收盤符合升檔條件
    EXP --> BASE: 維持條件不成立 且 dd > -6.5% 且非紅燈
    EXP --> HOLD: 維持條件不成立 且回撤未回到 -6.5% 以上或紅燈
    HOLD --> BASE: 收盤 dd > -6.5% 且非紅燈鎖定
    HOLD --> EXP: 連續 3 個交易日收盤再次符合升檔條件
```

#### 讀取失敗的處置

| 讀取失敗項目 | 處置 |
| :--- | :--- |
| 進場參數組（模式或狀態） | 用基準組 |
| 個人模式讀取失敗（收盤選擇器） | **不推進該使用者的選擇器**（守門參數組與升檔計數原樣保留）；MDD 判定照常，倉位文字用基準組 |
| `regime_profile_state` 暫時性讀取錯誤（MDD 守門收盤與盤中） | **略過該使用者本輪**（含未送達推播的重送），下一輪重試；不以基準門檻代替 |
| `regime_profile_state` 資料列毀損（`ValueError`，或 UTF-8 解碼造成的 `sqlite3.OperationalError`；MDD 守門收盤與盤中） | 以**基準（較嚴）門檻**判定並照常重送通知，記 ERROR，倉位文字用基準組；盤中不覆寫該列，僅收盤作業於 NYSE 交易日將其重置為保守初始狀態（基準組），重置失敗僅記錄、下次收盤再試 |
| `regime_profile_state`（通道 4 乾跑強平） | 沿用基準門檻的判定結果照常記錄 |

上述 MDD 守門的處置不分個人模式（固定保守或自動切換）一律適用，因為守門狀態照常讀取。戰報欄位在任何讀取失敗時以基準門檻顯示，並加註「守門參數讀取失敗：本欄暫以基準門檻（較嚴）顯示；參數列毀損時燈號判定亦改用基準門檻」。

#### Tier 1 段位與股數單位

Tier 1 的段位是 **100 股一手中的股數**，不是 NAV 百分比：基準 30／40／30（黃燈第一段 15），擴張 40／35／25（黃燈第一段 20）。黃燈推播、MDD 等級與慢牛豁免卡片一律以股數顯示（例如「由 30 股降為 15 股」「黃燈降檔 首段 15 股・單槽」「右側第一段慢牛豁免建倉（15 股）」），不再寫成百分比。這些段位股數是上限，出卡股數見 §2.27。第二、三段另以累計目標扣除現有持股為上限，跨參數組加碼不超過一手：

$$
n_k = \min\Big(s_k,\ \max\big(0,\ \textstyle\sum_{j \le k} s_j - q_{\text{held}}\big)\Big), \qquad k \in \{2, 3\}
$$

#### 通道 4 出場與總經前夕保留

- 保本鎖浮盈門檻與時間停損天數取**當下生效**的進場參數組，不固定在進場時點。體制離開 A 或解鎖失效後，既有部位立即改用基準組規則（保本觸發 +2.5%、路徑 A 為 +3.0%；T+3）。兩組皆另須達 +1R 或 1.0×ATR(1D)（§2.23 第 4 點）。基準與擴張的 `ch4_breakeven_trigger_gain_pct` 兩組現均為 +2.5%，路徑 A 在基準組另有 +3.0% 的路徑覆寫（§2.23）。
- MDD 強平門檻取守門參數組（基準 −6.5%、擴張 −10.0%）；黃／紅燈與體制 C 照舊強平。
- 上述出場卡與保本卡的送達確認、重試（含賣股卡的 Covered Call 提醒）見 §2.14，與參數組無關。
- 總經前夕尾盤平倉的例外（依序）：(1) 停損已上移至保本（兩組相同）；(2) 低風險例外，基準 MDD > −2.0% 且 −15% 跳空損失 < 0.50% NAV，擴張 > −3.5% 且 < 0.75%；(3) **僅擴張組**：浮盈 ≥ +1.5% 且有 STOP MARKET 保護。
- 「有 STOP MARKET 保護」以**使用者自填的 `active_orders`** 判定：同標的、`SELL`、`STOP`、`GTC_90`、`stop_price` > 0 且單一委託數量涵蓋全部引擎持股。這**不是券商確認**；委託建立時間 `created_at` 超過 90 天、缺值或無法解析者，視為已失效、不算隔夜保護；讀取失敗或缺值亦視為沒有保護。
- 低風險例外的跳空條件以檢核當下的股數 × 現價計算，門檻取檢核當下的參數組。通道 4 進場卡受 §2.27 首批上限限制（以下各組以同一組的卡片與門檻對照）：半額時名目至多 2.5%（基準）／4.0%（擴張）NAV，−15% 跳空損失約 0.375%／0.60% NAV，低於 0.50%／0.75%，除非其後價格上漲，跳空條件通常成立，由 MDD 條件決定；未半額時首批上限為 4.0%／8.0% NAV，只有實際名目 < 3.33%／< 5.0% NAV 時跳空條件才成立。

#### 不綁定的上限與前提更正

- **通道 4 名目上限**（綁定分界＝風險上限 ÷ 名目上限）：擴張組 10% 在停損寬度 < 6.0% 時綁定，基準組 6% 的分界是 5.0%；寬度更大時由風險預算決定股數。
- **第 0 段探針（第 0 段 A）**：兩組相同（1 檔、單檔與合計皆 2.5% NAV、停損虧損 0.20% NAV），擴張組不放大探針。否決用停損的 **8.0% 寬度上限**（`STAGE0_STOP_MAX_PCT`）與實際停損的 **3.5% 寬度上限**（`STAGE0_STOP_CAP_PCT`）兩組皆然（§2.11）。
- **RS 龍頭零股**：15% 資金 × 7.5% 寬度 = 1.125%，超過 1.1% 風險上限，故停損寬度 > 7.33% 時由風險上限綁定。
- **體制 B**：雙軌 22%、停損合計 1.4% 兩組相同，會壓過第 0 段探針／RS 龍頭零股的放寬。22% + 通道 4 名目 10% = 32%，使擴張組的 35% 合計上限不綁定。
- **體制 B 專屬參數不可達**：擴張組只在即時體制 A 時生效，所以 RS 龍頭零股與體制 B 合計上限的擴張值在現行切換規則下永遠不會生效（第 0 段探針兩組本就相同）。
- **未實作**：體制 A 正向槓桿 ETF 上限（≤ 30%）與等效淨 Delta 上限 +160% 沒有對應程式，不在參數組內。
- 五條底層限制（虧損不加碼、盤外禁新倉、體制 B 與零股禁 −3x、零股禁 CC、當日筆數熔斷與同日停損鎖）的判定函式不接受參數組；同日第一筆多單停損即鎖住所有通道新倉、加碼與 −3x 買入，「停損計入熔斷筆數」尚未實作（§5.5）。

#### 實際觸及範圍

| 範圍 | 隨參數組改變的內容 |
| :--- | :--- |
| 實推（LIVE） | 30D MDD 守門燈號、戰報欄位與黃／紅燈推播（守門組門檻；黃燈倉位文字取收盤持久化的進場組且模式為自動切換，不看即時體制）；T+1 准入卡的第一段股數、槽位與黃燈標籤；**Tier 1 確認期自選評估與卡片**（§3.9，含動態評分、段位／槽位，惟因 UOA 掃單階梯未接線實際不出 `ENTRY`）；**第 0 段探針（`STAGE0`）尾盤期與 RS 龍頭零股（`RS_LEADER`）確認期自選掃描與卡片**（RS 龍頭零股新倉目前停用、不出卡，見 §2.12；§3.9，含體制 B 雙軌合併上限與跨通道預算守門；惟如前段所述，擴張組只在即時體制 A 生效，RS 龍頭零股與體制 B 合計上限的擴張參數在現行切換規則下實際不可達；第 0 段探針兩組相同）；**通道 4 短線雙週期反轉共振（`CH4_DUAL_RESONANCE`）新倉進場掃描與卡片**（§3.9，含跨通道權益預算與總經 48h→8h 縮窗豁免門檻）；**Tier 1／第 0 段探針／RS 龍頭零股追蹤持倉出場與通道 4 持倉守護**（§3.8：`evaluate_tail_confirmation`、`evaluate_rs_leader_regime_exit`、`evaluate_stage0_time_stop`、`evaluate_post_close_breakdown`／`ACTION_BREAKDOWN_EXECUTE`，以及通道 4 保本卡（基準／擴張 2.5%，基準組路徑 A 為 3.0%）、T+3／T+4 時間停損、總經尾盤例外、MDD 強平；決策同步寫入日誌） |
| 僅純函式（無執行期呼叫端） | CC 開倉 Delta 區間（0.20–0.25 → 0.25–0.30；CC 平倉規則兩組相同） |

### 2.25 個股倉位分級：8 檔硬頂、Tier 2 與升級（`position_tiers.py`）

> **接線狀態**：**全帳戶個股 8 檔硬頂**與 **Tier 2（2 檔）、第 0 段探針（1 槽）子上限**已接線（`services/stock_slot_service.py::check_stock_slot` → `check_new_stock_slot`）。**Tier 2 進場卡**（`cogs/trading/push_engine_tier2.py`，直接實推）與**升級 Tier 1**（`check_tier2_upgrade`，沿用 Tier 1 第 2 段加碼卡）已接線；8／21 EMA 出場見 §2.14。

#### 層級閘門的呼叫方式

- `check_stock_slot(user_id, symbol, tier, *, is_upgrade=False)`：`tier` 省略時為 Tier 1；`is_upgrade=True`（Tier 2 升級 Tier 1）只檢查總檔數。
- 第 0 段探針以 `STAGE0_PROBE` 呼叫，因此探針槽位 1/1 生效（`BLOCK_PROBE_SLOT_CAP`）：第一筆探針不論已持有或僅有待登記進場卡，第二筆都被擋。其餘進場卡沿用 Tier 1。
- `_send_entry_card` 對非 Tier 1 的請求另須再通過一次 Tier 1 檢查：既有 Tier 2 持倉或待登記 Tier 2 卡的標的不得改走探針。非 Tier 1 的請求（Tier 2 與第 0 段探針）在標的已有待登記進場卡（含未鏡像的 T+1 P1 實推；讀取失敗同樣視為有）時一律不送，因此第 0 段探針不會對已有待登記卡的標的再出第二張探針卡。

#### Tier 2 事件豁免與早晚報狀態行

- **靜默防火牆豁免**：`SignalRequest.exempt_events` 僅對 `channel = "TIER2"` 的 P1 `NEW_POSITION` 生效，可豁免的事件詞限 `PCE`、`CPI`，且僅在事件前 4 小時（`TIER2_EXEMPT_PRE_HOURS`）至事件後 30 分（黑窗結束）之間；利率決策類一律不豁免，同一事件名稱另含未豁免的總經詞（如非農）也不豁免。Tier 2 閘門（`silence_gate.tier2_blackout`）與靜默防火牆共用同一判定，並把命中的字面詞填入 `exempt_events`。
- **早晚報體制欄位**：在體制行之後列出帳戶層 Tier 2 狀態與 `個股槽位 X/8`。Tier 2 行的開放／關閉由 `format_tier2_account_line` 決定（閘門放行但持倉、NAV、名目或風險額度、槽位不足或缺值仍顯示 `關閉（0%）` 並附原因）（此行不反映 `/notif_settings` 的頻道開關）。槽位讀取失敗顯示 `個股槽位 未知`，達 8 檔附 `（已滿，暫停新開個股）`。進場端另要求近期收盤 MDD 讀值，故此行顯示開放仍可能被拒。
  - 體制 B 且 Tier 2 開放時，在大盤體制行之後、Tier 2 行之前另加一行 `體制 B｜SPY/QQQ 底倉（HY OAS 🟢 開放 Tier 2 ≤ 5%）`；大盤體制行不被取代。
  - 兩行口徑不同：`個股槽位 X/8` 的 X 只計已登記持倉；Tier 2 行另計入待登記的進場卡。
  - `Tier 2：關閉（0%）｜狀態讀取失敗` 僅在整個區塊建構失敗時出現；單一讀取失敗顯示各自的原因（如 `NAV 缺失或無效`）。
  - HY OAS 尚無任何觀測資料時顯示關閉。

#### 已接線：全帳戶個股 8 檔硬頂

- **閘門路徑**：Tier 1（新倉與加碼）、第 0 段探針（`STAGE0`）、RS 龍頭零股（`RS_LEADER`）、通道 4 的進場卡與 Tier 2 進場卡（`push_engine_ch1.py::_send_entry_card`），以及 T+1 進場卡（`wall_break_entry.py::plan_t1_funding`）。
- **未閘門**：`SHORT_ENTRY`（做空進場訊號，目前由 `SHORT_ENTRY_DRY_RUN` 限為乾跑）未經本閘門，**關閉該旗標前必須先接上**。出場、停損、Covered Call 與核心輪動一律不受閘門限制。
- **計入範圍**：已登記的現貨持倉（長期持有除外）、最近 4 個日曆日內尚未消化的推播引擎進場卡，以及同一期間尚未鏡像成卡的 T+1 P1 實推。未標記的持倉一律計入，含空頭與股數不明者。待評估標的自身的待登記卡片或實推紀錄不視為「已占槽位」，不能藉此繞過上限。
- **不計入**：`SPY`、`QQQ`、現金等價物（如 `BOXX`）、槓桿／反向 ETF（`SLOT_EXCLUDED_SYMBOLS`；未列名的 ETF 一律當個股計），以及標記長期持有的持倉（`assets.buy_and_hold`，遷移 v115）。
- **阻擋代碼**：`BLOCK_STOCK_SLOT_CAP`（已達 8 檔）、`BLOCK_BUY_AND_HOLD_SYMBOL`（長期持有標的不另開戰術倉，引擎不對其發新進場卡）、`BLOCK_HOLDINGS_UNKNOWN`（持倉、進場卡或 T+1 紀錄讀取失敗，不開新倉）、`BLOCK_PROBE_SLOT_CAP`（探針槽位 1/1 已占用）、`BLOCK_TIER2_SLOT_CAP`（Tier 2 已達 2/2）、`BLOCK_TIER2_UPGRADE_REQUIRED`（既有 Tier 2 持倉或待登記卡的標的不得直接以 Tier 1 進場）。後兩者隨 Tier 2 進場卡實推而生效。
- **阻擋後行為**：四類進場卡 只記 log、不發私訊；T+1 被擋的卡改發 P2 觀察卡並附原因。
- **長期持有標記**：以 `/add_holding`、`/edit_holding` 或 `/dash` 的按鈕設定；股數歸零時清除。
- **部位層級**：引擎持倉與進場卡記錄 `position_tier`；`STAGE0` 為 `STAGE0_A`（含遷移回填的既有列），Tier 2 進場卡為 `TIER2_HTF_PROBE`，其餘為 `TIER1_ATTACK`。槽位判定依序取引擎持倉、未消化進場卡的層級，皆無者視為 Tier 1。
- **未消化加碼卡的估值**：Tier 2 額度與風險另計入已持有標的的未消化加碼卡（段位 $\ge 2$）：市值 = 卡片股數 × 進場價，風險 =（進場價 − 停損價）× 股數（停損高於進場價計 0，缺要素為缺值），層級沿用持倉現有層級（升級卡登記前不釋出 Tier 2 額度）；這些列不參與升級的股數／浮盈檢核與汰弱排序。
- **保守面副作用**：買進後很快賣出的個股，仍可能占槽到 4 日回看期滿；已持有 7 檔時，兩個尚未成交的訊號會互相阻擋；任一筆對應不到事件的 T+1 紀錄會阻擋所有新倉，直到超出回看期。
- **部署後確認**：`schema_versions` 的 `MAX(version)` 應不小於 126（遷移執行器遇鎖定錯誤只記 log 後繼續）。

#### 分級規則

- **8 檔硬頂**（`MAX_STOCK_SLOTS`；Tier 1 最多 8 檔 `MAX_TIER1_SLOTS`）：計槽 = Tier 1（含留存舊 Tier 1）+ Tier 2 + 第 0 段探針，以標的去重（多層以 Tier 1 計），股數 $\neq 0$ 或缺值即計；不含上述不計入的標的與長期持有持倉。$\ge 8$ 一律阻擋新標的。子上限：Tier 2 最多 2 檔、探針共用 1 槽。
- **Tier 2 上限**（佔 NAV）：單檔 `HIGH_COMPRESSION_BREAKOUT` 1.5%、`MTF_PS_PULLBACK` 3.0%；合計名目 5.0%（非 Tier 2 的長期持有持倉不計入名目；標記長期持有的 Tier 2 仍計入）；單筆風險 0.25%、兩檔合計 0.45%（風險含長期持有批次）。股數：

$$
N = \Big\lfloor \min\Big(\frac{\text{NAV} \times cap}{P},\ \frac{\text{剩餘名目}}{P},\ \frac{\min(0.0025 \times \text{NAV},\ \text{剩餘風險})}{P - Stop}\Big) \Big\rfloor
$$

- **停損**：$Stop = \min\big(\max(P - 1.5 \times \text{ATR}_{1D},\ L_{10d},\ 0.915 P),\ P \times (1 - 2.0\%)\big)$，無條件進位到分；最小寬度 2.0%（`TIER2_MIN_STOP_WIDTH_PCT`），$L_{10d}$ 缺值或不低於現價即不出卡。函式另支援「Tier 1 停損較緊時採用」，Tier 2 進場不傳入。
- **閘門**：僅體制 A／B、HY OAS 🟢 且非恢復鎖定、MDD `NORMAL`、逃生閥 `INACTIVE`、無當日多單停損、當日主動 $< 3$ 筆；任一缺值即關閉（0%）。標的已持有不得經 Tier 2 加碼。
- **技術**：`W／3D／D` 至少 2 個正向且日收盤 $\ge$ `21 EMA`；VWAP 與 15m 動能不否決。
- **事件**：黑窗內僅 `PCE`、`CPI` 豁免（`TIER2_MACRO_EXEMPT`）；財報距今 0–2 個美東日曆日阻擋，財報日未知放行並附註。
- **`DTE <= 2` 佔比** $\ge 50\%$ 或缺值：`WARNING` 且停用末日牆停利／R/R，不阻擋。
- **Tier 2 名目額度**：剩餘名目 $= \max(0,\ 5\% \times \text{NAV} - \text{Tier 2 市值})$，且總槽 $< 8$、Tier 2 $< 2$。任一必要市值缺值則額度為 0。同標的跨層時，批次自身層級或標的生效層級任一屬計費層級即計入名目與風險。
- **跨層門檻**（`evaluate_cross_tier_risk`；只限制 Tier 2，體制 B 或遲滯警戒態時套用）：留存舊 Tier 1 與 Tier 2 的未保本風險合計 $\le 1.00\%$ NAV（`CROSS_TIER_OPEN_RISK_MAX_PCT`），且留存舊 Tier 1 市值 $\le 40\%$ NAV（`LEGACY_TIER1_MV_MAX_PCT`）。未保本風險 =（均價 − 停損）× 股數，停損 $\ge$ 均價 ×1.002（`BREAKEVEN_LOCK_RATIO`）計 0；舊 Tier 1 不含長期持有與槓桿／反向 ETF。任一數值未知即阻擋（`BLOCK_CROSS_TIER_RISK`）。此時 Tier 2 本次風險上限 = min(0.45% 剩餘, 跨層剩餘, 0.25% NAV)。停損取引擎停損與有效 STOP 委託停損的較低者（委託停損須恰有一張未逾 90 天、涵蓋全部股數的 GTC_90 STOP SELL）。
- **升級 Tier 1**：見下方「升級 Tier 1（接線）」。升級後 Tier 2 檔數與額度釋出、總檔數不變。

#### 主題／板塊額度（`correlation_caps.py`、`services/stock_classification_service.py`）

所有個股進場卡（Tier 1、第 0 段探針、RS 龍頭零股、通道 4、Tier 2 新倉／加碼／升級、T+1）另受集中度限制：

| 上限 | 值 |
| :--- | :--- |
| 同一細分主題檔數 | $\le 4$（`MAX_SUBSECTOR_STOCKS`；已持有標的加碼免檔數限制） |
| 同一細分主題市值 | $\le 50\%$ NAV（`SUBSECTOR_MAX_PCT`） |
| 同一 GICS 大板塊市值 | $\le 75\%$ NAV（`SECTOR_MAX_PCT`） |

- **範圍**：只計個股戰術部位，並納入 4 個日曆日回看期間（`_ENTRY_CARD_LOOKBACK_DAYS = 4`）內的待登記進場卡／加碼卡與 T+1 P1 紀錄；長期持有、槽位排除清單與 ETF 不計。佔比達上限即鎖；股數受「細分主題剩餘額度」與「GICS 大板塊剩餘額度」的較小者限制，送卡前重檢。
- **分類來源**：細分主題取 Yahoo `industry`（Semiconductor Equipment 併入 Semiconductors）、大板塊取 Yahoo `sector`（GICS 近似）。依序查靜態對照表（`risk_engine.SECTOR_BENCHMARK_MAP`）→ KV `stock_classification:`（30 天內視為新鮮，過期備援最長 180 天）→ Yahoo（逾時 8 秒），逐欄合併。
- **未知**：分類未知的持股同時計入候選標的的主題與板塊；候選標的分類、任一市值或 NAV 未知即阻擋。回看期間內任一 T+1 P1 紀錄市值未知（`market_value=None`，含未鏡像 T+1 P1 紀錄，或缺少 `target_shares` 的已鏡像 T+1 P1 卡片）會以「持倉市值未知，無法計算主題／板塊額度」阻擋所有新進場，直到登記持股或逾 4 個日曆日。
- **卡片**：進場卡合規行附「細分主題 X n/4 檔・xx%／50%｜板塊 Y xx%／75%」。

#### Tier 2 進場卡（接線）

`Tier2EntryPhase` 於確認期（11:30–15:20 ET，時間窗未改）在 Tier 1／RS 龍頭零股／通道 4 對本輪全部標的評估完後，以同一排序再跑第二個迴圈；三者皆未開放且未啟用跨層門檻時本輪不掃描。三者皆關閉但跨層門檻啟用時只評估 Tier 2。當日額度先給既有進場卡。

**正向週期**（單一時間框架，$m$ 為該週期擠壓動能）：

$$
\text{Positive} \iff \text{GreenDot} \;\vee\; \text{Turbo} \;\vee\; (\text{Squeezing} \wedge m > 0)
$$

僅擠壓中不算正向；W、3D、D 任一資料缺失即無訊號，至少 2 個正向才成立。

**資料與 EMA 檢核**：日線只取交易日之前的已收盤資料，至少 63 根（3 × 21）。下列任一情況**沒有 Tier 2 訊號**：最後一根不是前一交易日、日線快取已到期（抓取失敗沿用舊資料）、D 擠壓的交易日與日線最後日期不同、D 擠壓收盤與日線收盤相差超過 0.1%（`MAX_D_CLOSE_DEVIATION`）。EMA 須同時通過「前一日收盤 $\ge$ 21 EMA」與「現價 $\ge$ 21 EMA」。

**子類型**（皆成立時取突破型，單檔上限 1.5%）：

| 子類型 | 條件 | 單檔上限 |
| :--- | :--- | :--- |
| `HIGH_COMPRESSION_BREAKOUT` | 擠壓進場判定為 `ENTRY` 且等級 T2／T3 | 1.5% |
| `MTF_PS_PULLBACK` | 日線動能 $> 0$、週線動能色非 `Red`、現價 $\le$ 21 EMA + ATR(1D) | 3.0% |

**其他檢核**：僅體制 A／B、主題／板塊額度、跨層門檻（體制 B／警戒態）、HY OAS 🟢（未鎖定且有 FRED 觀測）；財報日嚴格查詢失敗即不出卡；實際持股須明確為 0、且沒有待登記進場卡。股數依上述公式精算，**不經 §2.27 三取小，也不套用其通用減半**（如四巫日）；送卡前另須通過 0.25%／0.45% 的單筆／合計風險額度（剩餘風險為 0 或未知不出卡）與籌資計畫。閘門與股數所需的輸入缺值、讀取失敗或逾時（單步 15 秒）一律不出卡；缺擠壓矩陣或訊號不成立不寫日誌。例外：財報日查詢成功但日期未知只附警告放行；`DTE <= 2` 佔比缺失只附警告；VWAP 與 15m 動能僅作註記，缺值或不利皆不否決。

**送卡與帳本**：
- 每位使用者每輪最多 1 張 Tier 2 卡；P1 `NEW_POSITION` 占用當日主動交易額度（非通道 4 上限）與資金指令帳本，經靜默防火牆（冷卻鍵通道 `TIER2`）派發至 `push_engine_p1_entry`，去重鍵 `push_live_tier2_p1_{user_id}_{symbol}_{date}`。
- 進場卡帳本與日誌沿用通道 `CH1`、第 1 段，層級 `TIER2_HTF_PROBE`（不新增通道值）；帳本寫入失敗重試一次，仍失敗記 ERROR（缺帳本列會使持股不套用 Tier 2 的 8／21 EMA 退場並被當成 Tier 1）。
- 卡片標題 `[P1 准入買點]`，不以末日牆計停利、R/R 標示不適用；列停損、21 EMA、「Tier 2 名目已用」／剩餘名目、檔數與開放風險、正向週期、`DTE <= 2`／VWAP／15m 註記、「Tier 2 禁開 CC / 禁開 -3x」與「體制 B 禁止加碼」，並要求次一交易日前登記持股。跨層門檻啟用時另列「個股槽位 X/8｜跨層 Open Risk x.xx%／1.00%｜留存舊 Tier 1 市值 xx.x%（上限 40%）」。
- 進場卡是否推播只由 `/notif_settings` 的 `push_engine_p1_entry` 控制（無環境變數開關）：頻道關閉時不發送，送卡前認領的換倉額度與資金指令隨即撤銷。

#### 升級 Tier 1（接線）

Tier 2 持倉走 Tier 1 第 2 段浮盈加碼（§2.27），除升級判定外的加碼條件全部成立時，才呼叫 `check_tier2_upgrade`（評估時一次、送卡前再一次），通過後出同一張第 2 段加碼卡並註明「升級 Tier 2 → Tier 1」；僅限第 2 段。Tier 1 只在體制 A 執行。

- **放行條件**：浮盈 $\ge +1R$、體制 A 積極模式、金字塔加碼三條件（§2.27 閘門與評估器 `ENTRY`）、上述帳戶層閘門、該標的每筆股數 $> 0$、Tier 1 未滿 8 檔（滿額原因「全帳戶個股已滿 8/8」）、最近一根已收盤日線收盤 $\ge$ 8 EMA（日線不可用即拒絕）。
- **拒絕**：體制 B（`BLOCK_TIER2_NO_PYRAMID_IN_REGIME_B`）；遲滯警戒態在加碼閘門即以 `ALERT_BLOCK_REASON`（「A→B 遲滯警戒態，暫停新開 Tier 1 與加碼」）拒絕，不進到升級判定；清倉已排程——最新一筆 `BREAKDOWN_EXECUTE` 執行日為今日或之後且未取消，或執行日已過但仍為 `PENDING`／`REMINDED`；排程讀取失敗同樣拒絕。Tier 1 已滿時阻擋，汰弱優先序僅寫 log：(1) 空間耗盡 (2) 日收破 `8 EMA` 未站回 (3) 浮盈最低（缺值排同層最前）。前兩項為盤後落庫的連續天數 $\ge 2$，且評估日須為最近一個已收盤交易日，否則該旗標未知、不提前排序（定義見 §2.29）。讀取失敗或逾時一律拒絕。
- **層級轉換**：加碼卡在帳本列為 `TIER1_ATTACK`；持倉同步**消化該卡時**才把持倉由 `TIER2_HTF_PROBE` 改為 `TIER1_ATTACK`（總檔數不變）。轉換後不再適用 Tier 2 的 8／21 EMA 出場，改依 §2.14 的 Tier 1 EMA 規則（含啟用日條件）。

### 2.26 收盤體制序列、配置區間與核心輪動（`regime_allocation.py`）

收盤體制序列由 16:15 ET 收盤任務寫入；遲滯狀態機見 §2.4.1；配置區間、BOXX 上下限與整股指令為無 I/O 純函式（`regime_allocation.py` 是 BOXX 水位常數與配置說明文字的唯一來源）；`services/core_rotation_service.py` 唯讀組裝配置目標與輪動決策；`cogs/trading/push_engine_core_rotation.py` 派發唯一的輪動卡或 BOXX 歸集卡。系統只建議、不下單。

#### 收盤體制序列（`regime_close_daily`，遷移 v113、v126）

`services/mdd_guard_service.py::run_mdd_eod_job` 於每個 NYSE 交易日的使用者迴圈之後寫入一列：體制（A／B／C／UNKNOWN）、SPX 緩衝（百分比）、VIX、VTS、HY OAS 生效層級。整輪至多觀測一次；使用者清單讀取失敗當日仍寫入。觀測失敗或逾時（60 秒）記 UNKNOWN；非有限數值存 NULL。同日重跑僅允許 UNKNOWN 被已知體制覆寫。寫入失敗只記 log，不影響 MDD、選擇器與逃生閥；不回填歷史。狀態由最近 120 列重播。

- **收盤狀態不是 `FRESH` 且盤中非 C 時**，不出任何 A／B 的核心輪動，也不做進場籌資。新部署時序列是空的。

#### 配置區間（`resolve_allocation_zone`）

令 $b$ 為即時跨面板緩衝（§2.4.1）。依序判定：

| 區間 | 條件 |
| :--- | :--- |
| `C` | 盤中為 C，或 FRESH 收盤狀態為當日 C |
| 不出區間 | 收盤狀態非 FRESH，或盤中非 A／B |
| `B` | 收盤狀態為 B／C，或前一狀態為 C |
| 待確認 | 收盤 A，且 $b < -0.35\%$ |
| `ALERT` | 收盤 A，且狀態為 `AB_ALERT` 或 $b < 0\%$ |
| `HALF` | 收盤 A，且 $0\% \le b < +0.50\%$ |
| `AGGRESSIVE` | 收盤 A，進場模式擴張且 $b > 1.00\%$、VTS $\le 1.00$、HY 🟢 |
| `CONSERVATIVE` | 收盤 A 其餘 |

**待確認**（收盤 A、盤中跌破 $-0.35\%$）：以 `ALERT` 下限供個股籌資、不得賣出 SPY／QQQ；輪動決策回 `HOLD`（「體制尚待收盤確認」）、不出輪動卡、不記目標識別。

#### BOXX 目標水位（`resolve_allocation_target`）

| 區間 | BOXX（佔 NAV） | 說明 |
| :--- | :--- | :--- |
| `CONSERVATIVE` | 0%–5% | 其餘 SPY／QQQ 核心各半 |
| `HALF`、`ALERT` | 15%–25% | 下限為軟下限，只以閒置資金補足、不賣核心 |
| `B` | 0% | 閒置資金分批轉入 SPY／QQQ 核心各半 |
| `AGGRESSIVE` | 0% | 閒置資金分批停泊核心，個股進場由核心籌資 |
| `C` | 30%（硬下限） | 70% 核心（SPY 35% / QQQ 35%）+ BOXX 30% |

硬下限（取最高值；不足時賣出核心補足）：

| 條件 | 硬下限 |
| :--- | :--- |
| 體制 C | 30% |
| 生效 HY 層級為注意或減碼 | 20% |
| 生效 HY 層級為系統性 | 40% |
| 逃生閥啟動中 | 逃生閥指定下限 |

- 上限不低於下限；硬下限等於上限時顯示「核心上限 x%（SPY y% / QQQ y%）+ BOXX z%」。體制 C 且下限 $\ge 40\%$ 顯示「等比減碼核心 10%〔SPY 5% / QQQ 5%〕補至 BOXX ≥ 40%」。
- `AGGRESSIVE` 遇 HY 非 🟢 或逃生閥啟動即改按 `CONSERVATIVE`。
- **戰術緩衝**（15%–25%）：須同時成立 `/settings` 手動開關、宏觀條件、HY 🟢、區間為 `CONSERVATIVE` 或 `B`。宏觀條件（`tactical_buffer_trigger_service.py`，任一成立）：US10Y $\ge 5.0\%$、升息機率 $\ge 75.0\%$（非備援且未過期）、今日至下一個交易日（含）之間有尚未公布的美國 Tier-1 總經事件（往後 10 個日曆天僅用於尋找下一個交易日）。無法判定的條件列入說明；條件成立的重大事件另附「僅提醒，不阻擋」。
- 必要輸入（區間、HY OAS、遲滯鎖定、逃生閥、戰術緩衝開關）任一未知，或逃生閥啟動中但下限無效，即 `ok=False`、不買賣核心。體制 A 另要求緩衝與進場模式已知。
- **禁止買核心**：逃生閥資料故障、HY 系統性、逃生閥啟動中且未允許回補；MDD 黃燈同樣禁止。**禁止賣核心**：僅逃生閥資料故障與待確認。

#### 股數規則（`plan_core_rotation`）

只產生 `SPY`／`QQQ`／`BOXX` 整股指令。目標不可用、NAV／現金／持倉股數或價格缺漏無效、BOXX 持倉為負即整份拒絕；空頭核心腿不產生指令。單筆金額低於 `DEFAULT_MIN_TRADE_USD` = 500 美元不下單。整份最低行動金額 = $\max(500,\ \text{NAV} \times 1\%)$。

- **補硬下限**（BOXX＋現金低於硬下限且缺口達最低行動金額）：賣出核心使兩腿賣後相等（另一腿為空頭時本腿至多承擔一半），現金與賣出款買 BOXX；可賣部位不足時註記。
- **分批轉入核心**（允許買核心時）：閒置 = BOXX 市值＋現金；可轉額度 = min(閒置, 水位 − 上限×NAV)。只買不賣核心，先用現金、再賣 BOXX。

| 批次 | 條件 | 本次金額 |
| :--- | :--- | :--- |
| 標準 | 一般 | 可轉額度的 50%（卡片建議下緣 33%） |
| 尾數 | 50% 未達最低行動金額但全額已達 | 全部可轉額度 |
| 去拖累 | `HALF`／`ALERT` 且 BOXX 市值 > 30% NAV | 以 25% 為上限計可轉額度，取三分之一 |
| 第 1 階恢復 | 逃生閥恢復第 1 階 | min(可轉, max(10% NAV, 50% 可轉)) |

- **CC 鎖定**：鎖定或鎖定股數未知的股數不賣，不轉嫁另一腿，並列出需先平倉 CC 的股數。
- **安全檢查**（`rotation_plan_violations`）：指令僅限三檔、股數為正整數、價格有效、賣出不超過未鎖定持股、買進不超過可動用現金加賣出款、同一標的不得同時買賣。任一違反即視為 `INSUFFICIENT_DATA`、不出卡。

#### 體制 C 兩段式減碼（`plan_regime_c_trim`）

1. **① 出清個股**：非長期持有、非槽位排除清單的個股（估值未知者計 0；報價總預算 5 秒）。
2. **② 減碼 SPY／QQQ**（限首輪限價窗執行）：缺口 = 下限×NAV − 閒置 − 個股出清款；有缺口才減碼（兩腿賣後相等）。出清款超額只在卡片註明「入帳後補回核心」，未入帳前不產生買單。

有個股待出清時即使沒有核心指令也出卡；當日已發歸集卡或主動額度已滿時仍送達步驟卡，但不附下單股數。

#### 決策服務（`services/core_rotation_service.py`）

唯讀回答「此使用者現在需要什麼輪動、原因為何」：不寫資料庫、不推播、不佔額度。`load_rotation_market_context` 每輪載入一次：收盤體制狀態（`load_regime_state`）與即時 VTS、跨面板緩衝（逾時 5 秒，取較小值）；收盤紀錄無法讀取且盤中非 C 時回 `ok=False`。`resolve_user_allocation` 是輪動、進場籌資、配置偏離靜音與簡報共用的唯讀配置目標。

依序判定，第一個不通過即停止：

1. 市場資料不可用、即時體制未知、收盤資料過期或緩衝未知 → `INSUFFICIENT_DATA`。
2. 最新輪動紀錄讀取失敗 → `INSUFFICIENT_DATA`。
3. MDD 讀取失敗 → `INSUFFICIENT_DATA`；紅燈或狀態無法判讀 → `HOLD`；黃燈續行但禁止買核心。其後檢查回撤資料是否出自近期的真實讀值（`last_dd` 有限、評估日與最新 `ok` 快照日不在未來且落後不超過 `MDD_MAX_LAG_TRADING_DAYS` = 1 個交易日、評估日算得出收盤讀值）；不可用時僅零部位帳戶放行，其餘 → `INSUFFICIENT_DATA`。
4. HY OAS 嚴格讀取失敗、最後觀測日缺值或晚於今日、或落後超過 `HY_MAX_LAG_TRADING_DAYS` = 3 個交易日 → `INSUFFICIENT_DATA`。
5. 逃生閥：讀取失敗 → `INSUFFICIENT_DATA`；MDD 紅燈靜默天數 > 0 → `HOLD`。啟動中依政策取 BOXX 下限與可否回補（回補僅限首輪限價窗）。狀態非 INACTIVE、冷卻天數為 HY 紅燈天數但非 HY 紅燈觸發者視為資料故障，核心不買不賣。
6. 進場模式：逃生閥啟動中或待確認一律非積極；否則僅「自動切換」且狀態列觀測日等於最新已收盤交易日時採其進場參數組，過期或讀取失敗為未知（僅影響體制 A → `INSUFFICIENT_DATA`）。
7. 戰術緩衝開關嚴格讀取失敗為未知；配置目標不可用 → `INSUFFICIENT_DATA`。
8. 待確認 → `HOLD`；今日（ET）已有輪動紀錄 → `HOLD`。這兩項優先於步驟 3–7 的失敗結果。
9. 帳戶快照讀取失敗，或 NAV、現金、擔保金、任一腿股數／價格／報價時間缺失，或報價超過 `QUOTE_MAX_AGE_SECONDS` = 900 秒、領先時鐘逾 60 秒 → `INSUFFICIENT_DATA`。
10. 可動用現金 = max(0, 現金 − Short Put 擔保金)；鎖定現金計入 BOXX 水位但永不用於買進。擔保金超過現金時禁止買核心。
11. 資金帳本中尚未成交的賣出股數自可賣持股扣除。體制 C 且帳本有未反映指令時只保留賣單。
12. 最低行動金額無法計算、計畫不可用或未通過安全檢查 → `INSUFFICIENT_DATA`。沒有任何指令與 CC 受阻時，另評估歸集單（§2.16）。
13. 有指令或歸集單時：帳本讀取失敗 → `INSUFFICIENT_DATA`；帳本有未反映指令（體制 C 防守賣出除外）→ `HOLD`。
14. 抑制重複，僅比對 `SENT` 紀錄：
    1. **受阻重複**（`is_repeat_of_blocked_rotation`）：目標識別相同、上次受阻、本次仍有 CC 鎖定或空頭腿，且核心指令方向、各腿持股與可賣股數皆未變 → `HOLD`。上次的持股或指令讀不到時視為重複。
    2. **未理會的卡片**（`is_ignored_rotation`）：本次為 `READY` 或 `CC_BLOCKED`、紀錄未受阻，且目標相同、持股未變、方向未變 → `HOLD`。

| 狀態 | 意義 |
| :--- | :--- |
| `READY` | 有可執行指令，或有個股待出清 |
| `CC_BLOCKED` | 無指令，因可賣股數被 CC 鎖定（或鎖定股數未知） |
| `NO_ACTION` | 資料完整，不需輪動（可能附歸集單） |
| `HOLD` | 依規則暫不動作（不附計畫） |
| `INSUFFICIENT_DATA` | 資料缺失或過期（不附計畫） |

- **目標識別**（`allocation_target_key`）：體制、優先序（固定核心優先）、BOXX 下限整數百分比、區間代碼。
- **忽略卡不重發**：方向只比「SPY／QQQ 出現過哪些買賣方向」以及「兩次都有 BOXX 指令時是否相反」。忽略期間新存入現金不另發卡；但若存款使核心方向改變，視為新指令而重發。
- **目標追蹤**（`services/core_rotation_target_tracker.py`）：派發端每次評估後把目標識別寫入 `kv_cache` 鍵 `core_rotation_target_{uid}`（`key`、`date`、`changed_on`；目標未知時不寫）。此前綴不在每日去重清理白名單內，**永不清除**。缺值、毀損或讀取失敗視為「未改變」。
- **提示**：緩衝 $\ge 0\%$、非體制 C、逃生閥未啟動、允許買核心且 BOXX 市值超過 max(5%, 目標上限) 時附「閒置資金優先停泊 SPY／QQQ 核心底倉（不計入 8 檔個股槽位）」。

#### 同日資金指令帳本

鍵為 `core_rotation_funding_{uid}_{交易日}`。任一卡（輪動、歸集、個股進場、T+1）送出前先記下全部股數指令與出卡當時持股；持股反映全部指令腿（達指令股數 95%）之前，不得再發用資金或賣股的卡（體制 C 防守賣出除外，且扣掉已指示股數）。讀取失敗視為不可動用。卡片未送達即撤銷該卡指令。舊日的列於寫入時清除（保留 3 天）。帳本只追蹤持股、不追蹤現金，故卡片皆提示先更新持股與現金。

#### 個股進場資金順序（`plan_entry_funding`／`fund_entry`）

Tier 1／第 0 段探針／RS 龍頭零股／通道 4 與 T+1 進場卡共用。

- **順序**：超出下限的可動用現金 → 超出下限的 BOXX → 未被 CC 鎖定的 SPY／QQQ（市值較大的腿優先）。
- Short Put 擔保現金計入下限，永遠不得動用；擔保金未足額或缺口未知時拒絕進場。
- 低於**硬下限**的缺口達整份最低行動金額時拒絕進場，須先完成核心輪動；軟下限（15%）不足時不動用現金與 BOXX，改由核心籌資。
- 鎖定股數未知的部位一律不賣；資金不足時整筆拒絕，不產生部分計畫。
- 另外拒絕：配置目標不可用、帳本有未反映指令或讀取失敗、今日輪動卡尚未反映在持股。
- 整組指令（含多檔賣出與買進）算 1 筆單日主動交易。

#### 派發階段（`push_engine_core_rotation.py::CoreRotationPhase`）

推播引擎每輪在盤後驗證之後、Tier 1 掃描之前執行（進場要看得到當日輪動紀錄與帳本）。階段先在盤中體制為 C 時寫入 `regime_intraday_c`（逾時 5 秒；失敗下一輪重試；`/settings` 的 `push_engine` 全體關閉或記憶體守門擋下該輪時不記錄），再派發：

- **時窗**：體制 A／B 僅在 10:00 ET 執行視窗（10:00–10:20）內；體制 C 在整個正規交易時段。對象為開啟 `push_engine` 掃描的使用者。市場輸入載入與單一使用者決策有逾時（整段 60 秒、單人 15 秒），派發本身不受逾時中斷。有終局結果（已送、`HOLD`、無事可做、頻道關閉、被靜默）者當日同一體制桶（C／非 C）不再評估；`INSUFFICIENT_DATA` 下一輪再試。
- **半日市與低量假日順延**：轉入核心的指令（有核心買單且無核心賣單）移除，卡片註明「半日市／低量假日：轉入核心順延至次一正常交易日執行」，不認領紀錄與額度（去重鍵 `push_live_core_rotation_defer_{uid}_{日期}`）；體制 C、HY 與逃生閥的減碼不順延。
- **順序**：頻道開關 → 靜默防火牆 → 認領當日紀錄（`core_rotation_daily`，`blocked = bool(plan.cc_blocked or plan.short_legs)`）→ 認領單日主動額度（僅有指令時）→ 記資金指令帳本 → `notify()` → 標記 `SENT`。
- **額度**：整張輪動卡計 **1 筆**主動額度，只受單日總上限 3 限制（不受非通道 4 的上限限制）。額度已滿時不出卡（下一輪重試）；**唯體制 C 含核心賣單的防守卡即使額度已滿照發**。無指令（僅 CC 受阻）的卡不佔額度。歸集卡不佔額度。
- **頻道**：體制 C 且含核心賣單或 CC 受阻走 `push_engine_p0_risk`（含個股出清步驟者同；紅色 P0 卡「核心輪動指令（體制 C 防守）」）；其餘走 `push_engine_p2_watch`（「核心輪動指令」）。靜默閘門的請求類型只看體制：**所有體制 C 輪動卡**（含走 `p2_watch` 者）以 `P0`／`EXIT` 請求，體制 A／B 以 `P2`／`SCHEDULED_EXECUTION` 請求。去重鍵 `push_live_core_rotation_{uid}_{日期}`。
- **一日一張**：同一使用者當日只有一張輪動卡；當日已發歸集卡者，僅體制 C 的核心賣出（含 CC 受阻）可再出輪動卡。**當日已出體制 A／B 輪動卡後，即使盤中轉為體制 C，同日也不再出防守輪動卡（決策回 `HOLD`），最快次一交易日。**
- **帳本拒絕**：退回認領並立即重新決策一次。
- **退回規則**：交給 `notify()` 之前任何中斷或回傳 → 帳本、額度、紀錄列全部退回。`notify()` 回 `False` → 全部退回（失去 leader 時下一輪重試，否則當日結束）。`notify()` 拋例外 → DM 可能已入列，**全部保留**。標記 `SENT` 失敗同樣保留。帳本撤銷失敗時保留紀錄列供下一輪處理。寧可少發、多計。
- **殘留 `CLAIMED`**：去重鍵已存在則補標 `SENT`；本行程可能已送達者不重發；其餘僅體制 C 且原卡含賣單時退回重發，否則只記一次警告。
- **稽核**：以 `CORE_ROTATION`／`BOXX_SWEEP` 事件（`WOULD_PUSH`／`SILENCED`）寫入 `push_engine_dry_run_log`，payload 不含淨值與現金。
- **卡片內容**：體制與目標、首次出卡提示、指令（賣單在前）、CC 鎖定股數、擔保金缺口、分批建議、體制 C 步驟、緩衝不一致提示（首行）、「整次輪動計 1 筆主動交易」、「完成後請先更新持股與現金」、「個股不建議賣出」（體制 C 省略）、三檔持股與價格、淨值／現金／擔保核對列、原因。

**資料不足時使用者看到什麼**：不發任何輪動卡或歸集卡，也不發「資料不足」通知，只記 log（同日同原因一次）；盤前／盤後簡報顯示「配置目標：資料不足（原因）」，個股進場卡因籌資方案被拒而不出准入指令。

#### 通知開關

輪動卡沒有環境變數開關，只由 `/notif_settings` 控制：輪動卡走 `push_engine_p2_watch`（體制 C 防守走 `push_engine_p0_risk`），歸集卡走 `push_engine_p2_watch`。頻道關閉時不發卡、不認領主動額度、不記資金指令；盤中體制 C 日期仍照常記錄。進場籌資是否可賣出核心部位不受頻道開關影響。

限制：yfinance 備援報價的時間戳是查詢時間，年齡檢查無法辨識備援回傳的舊價。

**部署注意**：請於非盤中部署（當日最後一個 tick 16:30 ET 之後、次日 09:30 ET 之前），避免切換當下重複出輪動卡。

### 2.27 個股進場部位三取小與日線停損（`entry_sizing.py`）

個股進場卡（Tier 1／第 0 段探針／RS 龍頭零股／通道 4 與 T+1）的股數與停損由 `market_analysis/push_engine/entry_sizing.py`（純函式）決定，市場資料由 `services/entry_sizing_service.py::load_entry_sizing_inputs` 載入。本節是這套規則的唯一完整說明，其他章節只連回本節。

**與原通道規則的關係**：原有的段位股數、通道百分比與虧損上限（§2.10～§2.12、§2.23、§2.24）保留為**上限**，本節只會讓股數更少、停損更緊（或相同）。原通道檢核與原股數籌資必須先全部通過：以原股數籌資不成立的卡一律拒絕，即使縮小後的股數買得起也不出卡。Tier 1 第一段與 T+1 另以單一個股上限檢核百股佔比（§2.10.1），原固定百股上限常數已移除。

#### 上限表（佔 NAV %）

列的選擇：生效進場參數組（§2.24）為擴張**且** HY OAS 為綠燈時用擴張列；基準組、或 HY OAS 非綠燈（含層級未知）時用基準列。

| 適用列 | 首批上限 | 單筆風險 | 單一個股上限 |
| :--- | :--- | :--- | :--- |
| 擴張列 | 8.0%（半額 4.0%） | 1.0%（半額 0.5%） | 25.0% |
| 基準列（HY OAS 綠燈） | 4.0%（半額 2.5%） | 0.5%（半額 0.25%） | 15.0% |
| 基準列（HY OAS 非綠燈或未知） | 4.0%（半額 2.5%） | 0.5%（半額 0.25%） | 6.0% |

- **半額**：四巫日，或 SPX 緩衝 $< +0.50\%$。各候選股數另與主題／板塊剩餘額度（§2.25）取小；遲滯警戒態或 Tier 1 未開放時不出加碼卡。半額只影響首批上限與單筆風險，單一個股上限不變。
- **不給上限（不出卡）**：HY OAS 為系統性壓力，或 SPX 緩衝缺值。
- 擴張組另有正式單一個股上限 33.0%（`AGGRESSIVE_FORMAL_SINGLE_NAME_CAP_PCT`），由使用者設定欄位 `formal_single_name_cap`（遷移 v116，預設關閉）啟用。只有擴張列會用到：生效參數組為擴張時以 `get_formal_single_name_cap_strict` 讀取，讀取失敗記 warning 並沿用 25.0%；基準組與 HY OAS 非綠燈不受影響。
- 通道 4 沒有專屬的風險百分比，本節一律套用上表的單筆風險；通道 4 評估器自身的名目與虧損上限（§2.23）仍作用於原股數。

#### 股數公式

令 $P$ 為定股價（四類進場卡 取 $\max(\text{現價}, \text{進場價})$；T+1 取現價四捨五入到分，同時作為進場價），$\text{Stop}$ 為下述最終停損，$n_0$ 為原通道股數，$q$ 為現有持股，$r$、$b$、$s$ 為上表的單筆風險、首批上限、單一個股上限（小數）：

$$
n = \min\!\left(n_0,\ \left\lfloor \frac{r \times \text{NAV}}{P - \text{Stop}} \right\rfloor,\ \left\lfloor \frac{b \times \text{NAV}}{P} \right\rfloor,\ \max\!\left(0, \left\lfloor \frac{s \times \text{NAV} - |q| \times P}{P} \right\rfloor\right)\right)
$$

$n < 1$ 即不出卡。原通道股數 $n_0$：Tier 1 第一段為評估器股數與 MDD 等級第一段股數取小，其他段位與第 0 段探針／RS 龍頭零股／通道 4 為評估器的目標股數；T+1 為 MDD 等級第一段股數（紅燈或未知時取參數組第一段股數，該情況本就不發 P1）。

卡片股數說明只寫建議股數與以 % NAV 表示的瓶頸，例如「建議股數 16（瓶頸：首批上限 2.5% NAV）；半額：四巫日」，不列其他候選股數（四類進場卡 的各候選股數寫入診斷欄 `sizing_candidates`）。卡片、籌資、資金帳本、進場卡帳本與同輪預留共用定股後的同一組股數與停損。

#### 停損公式

令 $E$ 為進場價，$S_{\text{ch}}$ 為原通道停損，$L_{10}$ 為 `trade_date` 之前 10 個已收盤交易日的最低價，$w$ 為最小寬度（Tier 1／RS 龍頭零股與 T+1 為 2.0%，通道 4 為 2.5%）：

$$
S_{\text{daily}} = \max\big(E - 1.5 \times \text{ATR}_{1D},\ L_{10},\ 0.915 \times E\big)
$$

$$
\text{Stop} = \Big\lceil \max\big(S_{\text{ch}},\ \min(S_{\text{daily}},\ E \times (1 - w))\big) \Big\rceil_{\$0.01}
$$

- 套用公式前先檢查輸入（第 0 段探針不適用）：原通道停損 $S_{\text{ch}} \ge E$ 直接拒絕；$L_{10} \ge E$（進場價位於或低於 10 日結構低點）時停損無法計算，不出卡。
- 停損無條件進位到分，且必須 $< E$；不會低於原通道停損。
- **第 0 段探針（`STAGE0`）沿用自身停損**（§2.11），不套用日線停損，也不抓日線資料。
- T+1 的五道閘門仍以 15 分 K 停損判定；日線停損只影響定股與卡片上的停損、R/R、最大虧損。四類進場卡 停損改變時，每股風險與 R/R 依新停損重算。
- 日線停損較原停損緊時，卡片停損依據改寫為日線停損說明。

#### 浮盈加碼卡（Tier 1 第 2／3 段）

實際持股不為 0 的標的只有下列條件全部成立才會出卡；其他持股（含手動買入、其他通道部位）一律只寫 `INFO`。

- **引擎部位**：`push_engine_positions` 有該標的的 Tier 1 部位、段位 1 或 2、層級 `TIER1_ATTACK` 或 `TIER2_HTF_PROBE`（Tier 2 另須通過升級判定，§2.25；`pyramid_gate` 對 Tier 2 永遠不回 `allowed`，只回 `tier2_conditions_met`），且 `entry_card_id` 對得到 Tier 1 第 1 段進場卡。
- **待執行清倉一律不加碼**（`push_engine_ch1.py::_add_on_exit_refusal`，判定同 Tier 2 升級鎖 `_exit_refusal`）：任何浮盈加碼卡（Tier 1 與 Tier 2 升級）在最新一筆 `BREAKDOWN_EXECUTE` 執行日為今日或之後且未取消、或執行日已過但仍為 `PENDING`／`REMINDED` 時拒絕；排程讀取失敗或逾時同樣拒絕。閘門放行時與送卡前各判定一次。\n- **放行閘門**（`pyramid_gate.evaluate_add_on_gate`）：首批卡有停損（低於均價）、股數與進場價；持股數等於追蹤股數且不超過引擎出卡總股數（首批卡加上各段最新一張已消化加碼卡的 `target_shares`）；均價與進場卡相符；現價高於均價且浮盈達 +1R 或 1.0×ATR(1D)；**已登記停損**（涵蓋全部持股的 GTC_90 STOP MARKET，取法同 §3.8.1）不低於均價 ×1.002 且距現價至少 1%；MDD 狀態為已確認的正常（`last_dd` 有限、`last_eval_trade_date` 落後最近收盤交易日不超過 1 個交易日，且該日算得出收盤回撤讀值；從未評估、過期或無讀值一律視為未知）；日線 D、3D 動能 > 0；最後一根已收盤 65m 收盤站上當日 VWAP 或 65m EMA8；沒有待消化的加碼卡；第 3 段另要求第 2 段卡在前一交易日以前送出。
- **待消化**：加碼卡未被持倉同步消化，且今日為其送出日或次一交易日。窗口過後可再出新卡。
- **提前拒絕**：缺首批卡、未登記停損或有待消化的加碼卡時直接拒絕，不載入行情。
- **帳本寫入**：加碼卡送達後寫帳本失敗會重試一次，仍失敗記 ERROR。
- **讀取失敗**：任一資料讀取失敗或整體超過 30 秒，本輪不出卡。
- **評估器輸入**：持股數無條件進位；第一段均價與總均價皆用追蹤均價；原牆為 `resolve_original_wall(首批卡當時 Call Wall, 近期突破舊牆)`，且該突破事件（近期放量收盤突破紀錄）的日期須不早於首批卡送出日，否則視為缺值；新牆為目前 Call Wall（以上牆位皆為段位條件用的 edge 牆；空間與 R/R 用 DTE ≥ 5 CallWall，§2.9.1）；帶量突破＝原牆存在；原牆翻支撐＝`is_max_positive_support`；合併停損＝已登記停損。第 3 段另須解鎖積極多頭額度。
- **持股標的的非 `ENTRY` 結果**只寫 `INFO`：不出 P2、不做影子評估、不寫 OpEx 重估清單、不評估通道 4。
- **送卡前再核對**：MDD 須仍為已確認的正常、持股數須與閘門判定時一致；第 2 段另須現價高於原牆且非回踩進場。
- **股數與停損**：股數仍為本節三取小（`batch` 上限在卡片上稱「單批上限」）；最終停損 = max(本節停損, 已登記停損)，無條件進位到分，必須低於進場價且距進場價至少 1%，否則不出卡。已登記停損勝出時依新停損重算 R/R 與最大虧損，卡片停損依據註明沿用已登記停損。因停損不低於均價 ×1.002，停損觸發時合併部位虧損不大於本批單獨虧損（不含跳空）。
- **卡片**另附「加碼後共 N 股，合併停損 $X；成交後請於次一交易日前登記持股與均價，否則可能重複收到加碼卡」。
- 加滿後持股達 100 股即符合既有 Covered Call 賣出階段的股數條件（§2.15）。

##### 保本停損上移提醒

加碼被拒且 `AddOnGate.breakeven_ready` 時（部位條件全部成立、停損缺失或低於均價 ×1.002、保本價距現價至少 1%），在只寫拒絕原因的 `INFO` 列之外，另出一張 P2 保護建議卡「[P2 保本停損上移提醒]」。

- **範圍**：Tier 1 引擎部位（段位 1 或 2、`TIER1_ATTACK` 或 `TIER2_HTF_PROBE`、有首批卡、持股數等於追蹤股數）；手動持股與其他通道不提醒。僅在 Tier 1 的評估路徑執行（11:30–15:20 ET、體制允許 Tier 1、標的在自選清單且財報日查詢成功）。Tier 2 的保本提醒因此只在體制 A 出現（體制 B 不執行 Tier 1）。
- **獨立於加碼拒絕原因**：有待消化的加碼卡、MDD 非正常、65m 或動能條件不成立都不影響提醒；提醒只需帳本與委託讀取成功及日線 ATR（`breakeven_ready` 判定），不載入 MDD 與 65m。帳本、委託或 ATR 讀取失敗／逾時一律不提醒。
- **卡片**：標的、股數、均價、未實現獲利、建議停損價（均價 ×1.002 無條件進位到分）、「先撤舊單，再掛涵蓋全部股數的 STOP MARKET（GTC_90）並於系統登記」、「上移後即符合浮盈金字塔加碼條件 1」。任一數值缺失即拒絕出卡。
- **已達保本即不提醒**：不低於均價 ×1.002 的有效 `SELL` STOP MARKET（GTC_90、未逾效期；單張或多張合計）涵蓋全部持股時不出卡、不標記，且不載入 ATR。
- **停損現況文字**：沒有單張涵蓋全部股數的有效 STOP MARKET、但登記了其他賣出停損類委託（股數不足、分拆、類型或效期不符）時，卡片如實說明，不宣稱沒有停損；沒有任何賣出停損類委託時寫明查無，若有方向登記為 `BUY` 的停損類委託一併指出。
- **不得下調既有保護**：最高停損價只取 `SELL` 委託。高於保本價（不論是否已有涵蓋全部股數的停損）時提示不得下調；有任一賣出追蹤停損時註明其目前價位未知、不得以更低停損取代。兩者任一成立時，指示改為「低於保本價的停損上移至保本價；已高於此價者維持原價」，不出現「先撤舊單」。
- **待消化加碼卡**：另附「若已依加碼卡掛單，請以加碼卡的股數與停損為準」。
- **派發**：`SignalRequest("P2", "EXIT", 標的, "CH1", 段位, scope="BREAKEVEN")`，`EXIT` 屬保護建議（白名單，不佔交易額度，不寫資金與進場卡帳本），頻道 `push_engine_p2_watch`，去重鍵 `push_live_ch1_be_{user_id}_{symbol}_{stage}_{date}`。
- **次數**：送達後（含 `notify()` 例外、可能已入列）以 `mark_breakeven_notified` 寫入 `breakeven_notified_date`，持倉同步推進段位時清除，故每段至多一張；未送達或被靜默者不記錄，之後的評估會再試。

#### 缺值與失敗處理（fail-closed）

| 情況 | 處置 |
| :--- | :--- |
| 體制決策缺值、HY OAS 系統性壓力、SPX 緩衝缺值 | 不出卡 |
| HY OAS 層級未知 | 用基準列，單一個股上限 6.0% |
| 四巫日判定失敗 | 視為四巫日（半額） |
| 日線資料載入失敗、最新已收盤 K 棒距 `trade_date` 超過 7 個日曆日、$\text{ATR}_{1D} \le 0.01$、不足 10 個交易日（第 0 段探針不適用） | 停損無法計算，不出卡 |
| $L_{10} \ge E$（第 0 段探針不適用） | 停損無法計算，不出卡 |
| 原通道停損 $\ge E$（套用停損公式前即拒絕） | 不出卡 |
| $E$、定股價、原通道停損、NAV、現有持股任一缺值或無效，或最終停損不低於進場價 | 不出卡 |
| 股數資料讀取逾時或失敗 | 不出卡 |

「不出卡」在四類進場卡 為只寫 INFO 紀錄、不發私訊；T+1 則改發 P2 觀察卡並附原因（[`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md) §3.3.3）。

#### 範例

基準組、體制 A、HY OAS 綠燈、SPX 緩衝 +1.20%、非四巫日，Tier 1 第一段（$n_0 = 30$）。NAV \$80,000、現價與進場價 \$120.00、未持有、$\text{ATR}_{1D} = 3.60$、$L_{10} = 114.00$、原通道停損 \$112.80：

- $S_{\text{daily}} = \max(114.60,\ 114.00,\ 109.80) = 114.60$；$\text{Stop} = \max(112.80,\ \min(114.60,\ 117.60)) = 114.60$。
- 候選股數：原通道 30、單筆風險 $\lfloor 400 / 5.40 \rfloor = 74$、首批 $\lfloor 3200 / 120 \rfloor = 26$、單一個股 $\lfloor 12000 / 120 \rfloor = 100$。
- 建議 **26 股**（瓶頸：首批上限），最大虧損 $26 \times 5.40 = \$140.40$（0.18% NAV）。若當日為四巫日，首批上限減半，改為 16 股。
- 百股佔比 $100 \times 120 / 80000 = 15.0\%$，未超過單一個股上限，Tier 1 第一段檢核通過；且須先能以 30 股籌資。

#### 已知限制

- 單筆風險很少成為瓶頸：日線停損把寬度限制在約 8.5% 以內（$0.915 \times E$），而風險上限除以首批上限的分界寬度為 10%～12.5%。
- 體制 B 的 SPX 緩衝為負值，必然低於 +0.50%，因此永遠半額。
- T+1 的 P1 推送紀錄表（`wall_break_t1_sent`）不含停損價與股數；這兩欄記在進場卡帳本（§3.8.1），只靠推送紀錄鏡像出的帳本列沒有它們，因此不能加碼。

### 2.28 Tier 1 盤後部分停利建議（`partial_profit.py`、`push_engine_profit_space.py`）

收盤後，對「停損已保護本金」的 Tier 1 部位在出現上方壓力時，建議賣出固定 1/3。只建議、永不下單，不建立任何排程動作；每段部位生命週期一張卡。

**對象**：引擎持倉通道為 `CH1`／`RS_LEADER`／`CH4`、生效層級 `TIER1_ATTACK`、股數不為 0、非 `buy_and_hold`、`partial_profit_notified_date` 為空。`STAGE0` 與 Tier 2 一律不適用。

**前提與股數**：令 $Q$ 為登記持股、$E$ 為成本、$S$ 為**登記中**涵蓋全部持股的 `STOP MARKET`（`GTC_90`、未逾 90 天）賣單最高停損價（`_protective_stop_price`；不以引擎持倉的 `stop_price` 回退）：

$$
\text{Protected} \iff S \ge \mathrm{round}(E \times 1.002,\ 2)
$$

$$
k = \left\lfloor \frac{Q}{3} + 0.5 \right\rfloor, \qquad \text{可拆分} \iff 0.25 \le \frac{k}{Q} \le 0.40
$$

1、2 股不拆分。兩項任一不成立即不抓任何期權資料。另外要求本交易日的收盤報價（報價時間缺值或非本日一律拒用），且收盤價須高於 $S$。

**四項觸發**（任一成立即出卡），令 $C$ 為收盤價：

| 觸發 | 條件 | 資料源 | 缺值（`MISSING`）條件 |
| :--- | :--- | :--- | :--- |
| 貼近 CallWall | $(W - C) / C < 1.5\%$（嚴格） | `load_dte5_call_wall`（DTE 5–45 前 4 個到期日） | 載入失敗、鏈過期或品質不足；20 日平均成交額取不到（不退回 \$500K 絕對下限）；`is_dte5_wall_effective` 不成立的紙牆（`wall_gex` 除以 0.01 還原原始尺度後，低於門檻 $\max(500{,}000,\ 10^{-5} \times ADV \times 100)$；與 §2.9.1 同一份換算） |
| 遠離 Max Pain | $(C - MP) / C \ge 15\%$ | `get_unified_max_pain`，到期日＝`select_dte5_expiries` 第一個（DTE ≥ 5），`max_cache_age_s` = 4 小時 | 降級、斷路（偏離超過 30%）、過期、`data_as_of` 缺值或非本交易日、回傳到期日不符 |
| Skew 高分位 | 百分位 $\ge 90$ | `calculate_skew` | `is_fallback`、`error`、百分位缺值或越界、百分位母體為 `INTRADAY_FALLBACK` |
| 重倉 PUT BTO | 既有重倉條件（≥ 5,000 口、排除避險／跨式／翻向／已穿越）且 DTE ≥ 14 | kv `uoa_{SYM}` | 快取不存在或非清單、寫入時間不是本交易日收盤前 60 分鐘之後、僅有的合格列缺可用 `dte` |

UOA 快取不沿用盤中進場的 30 分鐘年齡上限：掃描在收盤後停止，該上限在盤後節點必然過期。

**結果**：任一觸發 → 出卡（缺漏的資料源列在卡片末行）；無觸發且任一缺值 → `DATA_GAP`（絕不視為安全），每人每標的每日寫一筆 `EXIT_DATA_INVALID` 日誌（`node = PARTIAL_PROFIT`），視窗內重試；四項皆取得且未觸發 → 本日結案。市場資料每標的依序抓取，有觸發或四項齊全時當日沿用。

**載入時限**：本階段與 P0 出場重試共用序列化的 tick，故載入有上限：單一標的四個資料源合計 30 秒、每個 tick 合計 90 秒。逾時或預算用盡的資料源視為 `MISSING`（已載入者保留）；下一輪嘗試次數少的標的優先。

**出場優先**：本階段排在盤後驗證節點所有出場檢核之後，並要求該標的本日 Tier 1 EMA 檢核已有結論（CH4 另須 T+3 時間停損檢核有結論）；資料缺漏、檢核失敗或啟用日讀寫失敗一律等下一輪。下列任一成立時不出卡：

- 本日 8 EMA 處置卡（`TIER1_EMA8_ACT`）或 21 EMA 全數出清；
- 次一交易日已有 `BREAKDOWN_EXECUTE`／`CH4_TIME_STOP` 排程（`PENDING`／`REMINDED`），或本日有同類排程（`PENDING`／`REMINDED`／`EXECUTED`，收盤站回均線也不例外）；任一讀取失敗則重試；
- 本日已放行任何出場卡（保本鎖除外）。

**卡片與送達**：P2、`SCHEDULED_EXECUTION`、頻道 `push_engine_p2_watch`、去重鍵 `push_live_partial_profit_{user_id}_{symbol}_{date}`。內容依序為備兌提醒（規則同 §2.14；本日已送達賣出 CC 建議而登記顯示無 CC、或該去重鍵不可讀時，改列條件式平倉提醒）、觸發項目（含數字與到期日基準）、賣出 $k$／$Q$ 股、次一交易日首個執行時段（10:00 ET）、取消舊停損並為剩餘股數改掛單一 `STOP MARKET`（`GTC_90`，停損價不低於現有）、缺漏資料源。**確認送達後**才寫入 `partial_profit_notified_date`；未送達於視窗內重試；頻道關閉不落庫，下一交易日再評估。送出前另查**前一交易日**的去重鍵，已送達即補記、不再出卡（部位的 `opened_trade_date` 晚於前一交易日者除外）。

**部位生命週期**（旗標存在引擎持倉列上）：

- 加碼、Tier 2 升級與部分賣出保留旗標，不再建議；
- 全數賣出、持股同步移除該列後再買回，是新的生命週期，可再建議；兩次同步之間賣光又買回則該列未移除，沿用舊旗標；
- 前一交易日卡片送達後、當日內賣光並重新買回的部位，會依前一日去重鍵視為已建議；
- 防重只回看一個交易日：連續兩個交易日落庫失敗，或長週末後去重鍵已被 3 日清理，仍可能出第二張卡。

**已知限制**：

- `calculate_skew` 不回傳資料時間戳，無法檢查 Skew 是否為本交易日資料（僅能排除備援與錯誤結果）；
- UOA 常為 `MISSING`：盤中掃描只刷新非綠燈標的的快取（另僅 `/x` 終端查詢時刷新），`detect_uoa` 也只涵蓋最近 4 個到期日、取前 5 筆，因此「未觸發」不代表市場上沒有重倉 PUT。

---

### 2.29 Tier 1 空間耗盡與優先輪動候選（`space_exhaustion.py`、`push_engine_profit_space.py`）

收盤後找出「上方已無空間」的 Tier 1 部位，供汰弱排序（§2.25）讀取並發一則通知。只作排序參考：沒有賣出指示與股數、不建立排程動作、不占交易額度。

**對象**：引擎持倉通道為 `CH1`／`RS_LEADER`／`CH4`、生效層級 `TIER1_ATTACK`、股數不為 0；不看持有天數（T+3／T+4 之前即評估）。排在盤後驗證節點所有出場檢核與 §2.28 之後。

**輸入**：通過 §2.25「資料與 EMA 檢核」的日線（僅交易日之前），接上本交易日收盤報價組成的當日 K 棒。報價日期須為本交易日，且開高低收皆為有限正數、高低點不矛盾（容差 \$0.01）；最近 63 根日線的高低價須有效。不使用 `fetch_psq_matrix` 的 `D`（它收盤後仍不含當日）。

**當日成立**（兩項皆成立）：

$$
\text{Exhausted} \iff \frac{W_{\text{eff}} - C}{\text{Risk}} < 0.5 \;\wedge\; \text{Fading}
$$

$$
\text{Risk} = C - \text{compute\_tier2\_stop}(C,\ \text{ATR}_{1D},\ L), \qquad
L = \begin{cases} L_{10d} & L_{10d} < C \\ 0.915\,C & \text{其他} \end{cases}
$$

- $C$ 為收盤價；$\text{ATR}_{1D}$ 含當日 K 棒；$L_{10d}$ 為交易日之前 10 根日線最低價。停損公式即 §2.27 的日線停損（1.5 ATR、結構低點、$-8.5\%$ 封頂），**不套最小寬度與通道停損**。分母不使用持倉現有（可能已上移的）停損。
- $W_{\text{eff}}$ = `effective_ceiling`：DTE $\ge 5$ CallWall 與現價上方已確認 STO 硬封頂取小者（§2.22）。CallWall 沿用 §2.28 的紙牆檢核與缺值條件。本判定在收盤後執行，硬封頂只計**到期日晚於交易日**者（當日到期者不計；`effective_ceiling` 本身的到期規則不變）。
- 收盤恰好等於上緣（CallWall，或仍有效的已確認硬封頂履約價 $= C$）時 R/R 記 0，不是缺漏；上緣低於收盤或 CallWall 缺值才是缺漏。
- **Fading**：`analyze_psq` 的動能柱 `DarkBlue`（正值下降，卡片寫「減速」）或 `Red`（負值下降，卡片寫「轉負」）。`LightBlue`、`Golden`（回升）與零軸不算。動能未轉弱即直接判定未成立，不抓期權鏈。

**連續天數**（每個交易日只寫一次，`space_exhausted_streak`／`space_last_eval_date`）：

| 已存最後評估日 | 本日判定 | 寫入天數 | 通知日 |
| :--- | :--- | :--- | :--- |
| 本交易日 | 任意 | 不改 | 不改 |
| 前一交易日且天數 $\ge 1$，且開倉日不晚於該日 | 成立 | 天數 $+1$ | 保留 |
| 其他（含無紀錄、中間有缺漏日、前次天數 0、重新建倉） | 成立 | 1 | 清除 |
| 任意（非本交易日） | 未成立 | 0 | 清除 |
| 任意 | 資料缺漏 | 不寫入 | 不改 |

資料缺漏時什麼都不改；已存的評估日使下一次評估自然判為中斷。缺漏每人每標的每日寫一筆 `EXIT_DATA_INVALID` 日誌（`node = SPACE_EXHAUSTION`），視窗內重試。

**8 EMA 連續跌破**（`ema8_below_streak`／`ema8_eval_date`）：收盤低於日線 8 EMA 的連續交易日數，自開倉日起算（含）；開倉日未知不寫入。前一交易日已評估且開倉日不晚於該日者沿用已存天數 $+1$（歷史日線修正不改寫），否則（含重新建倉）自日線回算；更新失敗不影響空間耗盡判定；收盤不低於 8 EMA 歸 0。與 §2.14 的 8 EMA 出場卡分開計算，不影響出場。

**旗標時效**：`stock_slot_service` 在天數 $\ge 2$ 且評估日等於最近一個已收盤交易日時給 `space_exhausted`／`below_ema8_unreclaimed`，評估日過期給未知（`None`）；讀取最近交易日失敗同樣為未知，不影響槽位檢查。因此收盤後到盤後節點寫入前，兩旗標為未知。

**通知**：天數 $\ge 2$ 且本段未通知時發 P2（`SCHEDULED_EXECUTION`、頻道 `push_engine_p2_watch`、去重鍵 `push_live_space_exhausted_{user_id}_{symbol}_{date}`，標題「優先輪動候選」）。內容依序為 R/R 與上緣及其基準（`CallWall DTE>=5` 或「已確認 STO 硬封頂」）、「減速」或「轉負」、連續天數、「僅供輪動排序參考，非賣出指示」，以及有未平倉 Covered Call 或無法確認時的備兌排除行。**確認送達後**才寫入 `space_notified_date`；未送達於視窗內重試（跨重啟以落庫天數為準、卡片數值重新載入，重算不成立則不出卡）；頻道關閉不落庫。下列情況不發：

- 次一交易日已有 `BREAKDOWN_EXECUTE`／`CH4_TIME_STOP` 排程（`PENDING`／`REMINDED`）；讀取失敗或本日出場檢核未完成則重試；
- 本日已決定出場（盤後破底、21 EMA 全數出清、通道 4 清倉判定，或日誌已放行任何出場卡；保本鎖除外），即使沒有排程列；日誌不可讀則重試。8 EMA 處置不是出場，不在此列（本通知沒有賣出指示）；
- 長期持有部位（汰弱排序本就不含）；標記讀取失敗則重試。

**載入時限**：與 §2.28 共用每 tick 90 秒預算、單一標的 30 秒；預算用盡而略過的標的記 `WARNING`，下一輪優先。

---

### 2.30 盤前跳空洗盤與隔夜停損單稽核（`gap_stop.py`、`push_engine_gap_stop.py`）

盤前跳空可能讓既有 STOP MARKET 在開盤瞬間以惡劣價格成交。本節只給建議：**不下單、不修改或刪除使用者登記的委託單**。作業原則為「在線暫撤、15 分鐘實體 K 線確認、00:30 前必重掛最新總股數 STOP MARKET (GTC_90)」。全部掛在既有 tick 上，沒有新增排程、也沒有改動任何時間窗。

#### 判定規則（`market_analysis/push_engine/gap_stop.py`，純函式）

| 函式 | 規則 |
| :--- | :--- |
| `detect_gap_washout` | 盤前價 $P_{\text{pre}}$ **嚴格低於**觸發價 $T$ 才回 `WITHDRAW_ALLOWED`；任一缺值回 `DATA_MISSING` |
| `confirm_first_15m_body` | 首根 15 分 K（09:30–09:45）收盤 $C < T$ 回 `EXIT_MANUAL`，否則 `HOLD_PENDING_REHANG`；只看實體收盤、不看影線；缺值回 `DATA_MISSING` |
| `audit_overnight_stop` | 應保護股數 $=\lfloor \text{持股} - 100 \times \text{賣出 Call 口數} \rfloor$（口數讀取失敗或非整數口即為 `UNKNOWN`）；須恰有一張股數相符、未逾 90 天的 GTC_90 賣出 STOP MARKET；依序判定重複單、殘留單、超掛、漏掛、少掛 |
| `rehang_price_floor` | 停損價下限 $=\max(T, \text{引擎持倉停損價})$，不建議下調停損 |

#### 停損單股數異常

| 類別 | 意義 | 優先級 |
| :--- | :--- | :--- |
| `OVER_QUANTITY`（超掛） | 委託股數超過應掛股數（含應掛 0 仍有單），有開裸空或拒單風險 | P0 |
| `UNDER_QUANTITY`（少掛） | 部位裸露 | P0 |
| `MULTIPLE_ORDERS`（重複單） | 違反單券一用 | P0 |
| `ORPHAN`（殘留單） | 持倉 0 股仍有停損單 | P0 |
| `MISSING`（漏掛，含只有非有效類型停損單） | 部位裸露 | P0；長期持有部位為 P2 |

摘要行格式：「[P0] NVDA｜超掛：持倉 …／應掛 …／委託 …（差 +40）｜賣出超過持股，有開裸空或拒單風險」。稽核卡摘要上限 1,600 字、全卡 3,200 字，超出的標的只列代號。

**持倉面板即時核對**（`services/stop_reconciliation_service.py`，唯讀）：`Holdings` 兩個入口的 Embed 第一欄「🚨 停損單核對」列出上述異常（無持股時也核對）；任一標的無法確認時顯示「⚠️ 停損單核對失敗，請手動確認」。持股登記的預設建倉日為美東日期，欄位標示「建倉日 (ET)」。

#### 接線與時點

| 步驟 | 時點 | 行為 |
| :--- | :--- | :--- |
| 盤前判定 | 開盤前 10 分鐘內的 tick（`GAP_DETECT_LEAD`：09:22:30、09:27:30 ET；冬令 22:22／22:27、夏令 21:22／21:27 UTC+8） | 對象為持股 > 0 且有未逾期 GTC_90 賣出 STOP 的標的（排除 BOXX、SQQQ／SPXU／SOXS 與當日排定出清者），$T$ 取最高觸發價。另要求**實際時鐘**仍在盤前、報價時間戳為當日盤前且不舊於 15 分鐘（啟動補跑的格點時間可能落後於實際時間）。`WITHDRAW_ALLOWED` 先寫入 `DETECTED` 再推 P0；缺資料於下一個 tick 重試，最後一輪仍缺即合併推一張 P2（保留原停損、人工確認） |
| 首根 K 確認 | 既有 09:55 提醒視窗（首根 K 已定案） | 只看當日追蹤列。`EXIT_MANUAL` → `EXIT_ADVISED` 與 P0（首行為備兌提醒；僅適用已暫撤且仍持有者；當日該標的已記錄停損觸價則不推）。`HOLD_PENDING_REHANG` → `PENDING_REHANG` 與 P2「待重掛」（首行固定為：僅適用於已暫撤且仍持有者、先向券商確認、切勿下第二張；當日已觸價且未重新掛單時改為要求確認成交並更新持股、仍有持股才掛回，不寫「續抱」也不列股數）。缺 K 棒於視窗內重試，最後一輪推保守警示，列保持開啟 |
| 隔夜稽核 | 既有 10:00 執行視窗，每位使用者每日一次 | 對象為持有中的個股、帶停損賣單的標的與未結案追蹤列（扣除 `SLOT_EXCLUDED_SYMBOLS` 與當日排定出清者）。未達 `PROTECTED`／`NOT_REQUIRED` 者合併為**一張 P0**（股數異常摘要置頂，追蹤中標的排最前；無法判定列「無法確認」，不省略）；`buy_and_hold` 部位的非 P0 四類異常（非追蹤中）改列一張 P2。持股或委託讀取失敗於視窗內重試，最後一輪推「無法讀取停損單，請人工確認」（不算稽核完成） |
| 收盤後複查 | 既有盤後驗證節點 | 複查未結案追蹤列與當日排定出清的標的；該使用者的 10:00 稽核未完成（未送達、讀取失敗或未執行）時改稽核完整持股（長期持有仍列 P2）。仍未受保護者推一張 P0；仍持有的 −3x 部位一律要求先完成出清，不建議掛停損取代 |

**當日排定出清清單讀取失敗**：盤前不給暫撤指引（重試，最後一輪改推缺資料 P2）；首根 K 確認重試，最後一輪推缺資料警示；10:00 稽核不排除任何標的；收盤後複查重試，最後一輪推讀取失敗卡。

盤前判定只產生停損暫撤指引：新建倉、加碼與 BOXX 買賣在盤前的禁令不變。

#### 狀態轉移（`push_engine_gap_washout`，遷移 v120）

主鍵 (user_id, mode, symbol)，重啟後延續。

| 目前狀態 | 事件 | 下一狀態 |
| :--- | :--- | :--- |
| （無） | 盤前 `WITHDRAW_ALLOWED` | `DETECTED` |
| `DETECTED` | 首根 K 實體跌破 $T$ 且當日無停損觸價 | `EXIT_ADVISED` |
| `DETECTED` | 首根 K 實體守住 $T$ | `PENDING_REHANG` |
| 任一未結案 | 稽核為 `PROTECTED` 或持股歸零 | `RESOLVED` |
| 任一（含 `RESOLVED`） | 之後交易日再次跳空 | `DETECTED`（未結案時 $T$ 取新舊較高者） |

- 先前交易日未結案的列持續納入稽核，直到結案。當日的確認卡尚未結案時，確認視窗結束前不以稽核結果結案。
- 任一稽核標的若當日已記錄停損觸價、且沒有開盤後重新登記的 STOP 委託，即使登記單相符也列為「今日已記錄停損觸價，停損保護狀態待確認」（要求先確認成交並更新持股、仍有持股才掛回），追蹤列不結案。
- **保護狀態凍結**：列未結案期間，持倉同步不得下調或清空 `stop_price`，`breakeven_locked` 為真者維持為真（`freeze_washout_protection`）；上調停損與股數、成本照常同步。
- 盤前未用 `/remove_order` 刪除的登記單，開盤後觸價仍走 §2.14 的停損觸價路徑（同日停損鎖不變）。

#### 送達與去重

卡片沿用送達確認：未確認送達於同一視窗內重試，頻道關閉即結案。去重鍵為 `push_live_gap_washout_{uid}_{sym}_{date}`、`push_live_gap_data_{uid}_{date}`、`push_live_gap_confirm_{uid}_{sym}_{date}`、`push_live_overnight_stop_{uid}_{date}`、`push_live_overnight_stop_hold_{uid}_{date}`、`push_live_overnight_stop_unreadable_{uid}_{date}`、`push_live_overnight_stop_verify_{uid}_{date}`。P0 走 `push_engine_p0_risk`，P2 走 `push_engine_p2_watch`；皆不占每日交易額度。

**已知限制**：停損單狀態取自使用者自填的 `active_orders`，不是券商確認；只在券商端撤單而未更新系統者，稽核仍會判為有效。個股以外的部位（SPY／QQQ、反向與槓桿 ETF）只在暫撤追蹤中才稽核。

---

### 2.31 Long Call 進出場接線（`push_engine_long_call.py`）

判定規則、常數與限制見 [Long Call 衛星模組](12_long_call_satellite.md)；本節只記錄與本引擎共用機制的部分。

- **階段順序**：`_phase_long_call_exits` 排在 `_phase_execution` 之後、`_phase_tail` 之前（僅正規時段）；盤後驗證 `run_verify` 在 `_phase_verify` 內、`_profit_space.run` 之前；`_phase_long_call_entry` 排在 `_phase_cc_sell` 之後、OpEx 歸檔之前（僅 `[10:45, 11:15)` ET）。沿用既有 tick，沒有新排程。
- **靜默防火牆例外**：`channel = LONG_CALL_CHANNEL`（`"LONG_CALL"`）、P1、`NEW_POSITION`、且在 `clock.LONG_CALL_ENTRY_ET_WINDOW` 內，四項同時成立才略過「動能斷層期」理由；其餘阻擋理由照常。該通道的 `NEW_POSITION` 在窗外一律禁止（任何優先級）。
- **額度占用**：進場卡是 P1 `NEW_POSITION`，送出前認領當日主動交易額度（非通道 4 上限），`notify()` 確定未送出時退回。只有現金情境 B 出卡。
- **頻道**：進場 `push_engine_p1_entry`；本模組部位出場、排程提醒／執行、逾期補發與平倉指示後的每日未平倉提醒 `push_engine_p0_risk`（訊號種類 `EXIT`／`PRE_EXECUTION_REMINDER`／`SCHEDULED_EXECUTION`）；無卡部位提醒與無法判定彙整 `push_engine_p2_watch`。
- **去重鍵**：`push_live_long_call_entry_{user_id}_{symbol}_{date}`、`push_live_long_call_exit_{user_id}_{contract}_{action}_SCHED_{date}`／`_NOW_{date}`、`push_live_long_call_remind_{user_id}_{contract}_{action}_{date}`、`push_live_long_call_reminder_{user_id}_{action_id}_{date}`、`push_live_long_call_execution_{user_id}_{action_id}_{date}`、`push_live_long_call_overdue_{user_id}_{contract}_{date}`、`push_live_long_call_unclosed_{user_id}_{contract}_{date}`、`push_live_long_call_deferred_{user_id}_{contract}_{date}`（頻道關閉後的補發卡）、`push_live_long_call_notice_{user_id}_{date}`。
- **排程動作**：`ACTION_LONG_CALL_CLOSE`（`LONG_CALL_CLOSE`）寫入 `push_engine_scheduled_actions`，提醒與執行沿用既有首輪窗節點；頻道關閉時不送卡、不改狀態，該節點於視窗內重試，之後由逾期補發接手。
- **頻道關閉的全數平倉出場卡**：本模組部位（`CARD`）的出場卡因 `push_engine_p0_risk` 關閉未送出時記於狀態列（跨重啟），重開後由 `_phase_long_call_exits` 在正規時段補發一次；細節見 [Long Call 衛星模組](12_long_call_satellite.md) §3.4。
- **持倉報價**：出場評估的合約標記價先即時抓取（`force_live=True`），僅例外、逾時或 `MISSING` 時回退一般路徑（可讀 edge 快照），兩次共用同一時限。
- **狀態表**：`push_engine_long_call_state`（遷移 `v122`；`v123` 加 `close_all_sent_date`／`close_all_reason`；`v125` 加 `close_all_pending_at`／`close_all_pending_reason`／`close_all_pending_next_round`），`source` 為 `CARD`／`OBSERVED`，`status` 為 `PENDING`／`OPEN`／`CLOSED`；未結案列對（`user_id`, `mode`, `contract`）唯一，`mode` 使用 `DRY_RUN`。

---

### 2.32 新股輕倉事件例外（`ipo_light_event.py`、`push_engine_ipo_event.py`）

專為上市未滿 60 個交易日的大型／超大型新股（非 ETF、市值 ≥ $10B）提供獨立的輕倉事件例外路徑，避免標準 `W / 3D / D` 動能閘門將缺乏長週期歷史的新股無條件擋下；既有 `channel1_right_side.py` 與 `squeeze_entry/rules.py` 的標準閘門完全不放寬。

- **資格條件（任一不符或缺失即 fail-closed）**：
  - 上市交易日數：`1 <= listing_trading_days < 60`（從交易日往回計算 NYSE 交易日，達 `IPO_MAX_LISTING_TRADING_DAYS = 60` 即提早短路中止）。
  - 市值：`marketCapitalization >= 10,000.0` 百萬美元（即 USD $10B，直接沿用 Finnhub `company_profile2` 既有快取）。
  - 排除 ETF 與 `SLOT_EXCLUDED_SYMBOLS`；不要求 `Max Pain`（新股期權鏈常缺乏穩定 Max Pain）。
- **體制與時窗閘門**：
  - 僅限體制 A 且 `allow_channel1 == True`（`AB_ALERT` 遲滯警戒態一律阻擋），且位於確認期視窗（`11:30–15:20 ET`）。
  - 要求 MDD 等級已知且非 `RED_LOCKOUT`、HY OAS 可用且非 `TIER_SYSTEMIC`、財報非 0–2 日內隔離、資料非快取且 GEX 年齡 ≤ 30 分鐘、15 分 K 微觀資料可用。
- **四項進場準則（明確忽略 `W / 3D / D`）**：
  1. `65m` 擠壓動能有限且 `> 0`。
  2. 現價站穩 `Session VWAP`（`spot >= session_vwap`）。
  3. 有效上檔壓力牆（`effective_ceiling(DTE≥5 CallWall, 確認 STO 硬封頂)`）上方空間 `>= 2.0%`。
  4. 當日已收盤 15 分 K 棒同時段 RVOL `>= 1.5x`。
- **停損幾何與雙重上限倉位公式**：
  - 盤中 15m ATR 硬停損：`raw_dist = max(2.5 × ATR15, spot × 2.0%)`，`stop_price = ceil((spot - raw_dist) × 100) / 100`；若停損寬度 `> 8.0%` 或 `stop_price <= 0` 或 `stop_price >= spot`，一律 fail-closed。
  - 股數取小：`shares = floor(min(NAV × 1.5% / spot, NAV × 0.15% / (spot - stop_price), correlation_remaining_usd / spot))`；須滿足 `shares >= 1`、名目曝險 `<= 1.5% NAV` 且單筆最大止損 `<= 0.15% NAV`。
- **效能與帳本**：
  - 確認期先執行無 I/O 快速前置篩選（體制 A 且允許 Tier 1、`W` 缺失、`65m > 0`、`spot >= session_vwap`）；牆位以外條件全數通過才呼叫 `load_entry_call_wall`，且同一標的於多使用者迴圈內最多載入一次。
  - 重用 `Ch1DryRunPhases._send_entry_card` 與 `_entry_card_recorder`（`CHANNEL_CH1`、`stage = 1`、`TIER1_ATTACK`），去重鍵為 `push_live_ipo_event_p1_{user_id}_{symbol}_{date}`，無須資料庫遷移。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 第二層：體制路由器

判定順序嚴格為 if／elif／else：C → UNKNOWN（深層破位但輸入未知）→ A → B（淺負 `SHALLOW` vs 深負 `DEEP`）。

```mermaid
flowchart TD
    IN["route_regime(spot, gamma_flip, vix, vts_ratio, cc_open_blocked, rolling_30d_mdd, mdd_level)"] --> BUF{"緩衝可計算?<br/>(現貨與 Flip 有效)"}
    BUF -- 否 --> UNK1["UNKNOWN<br/>所有通道旗標 False"]
    BUF -- 是 --> C1{"深層破位三重硬鎖?<br/>buffer &lt; -1.0%<br/>VIX ≥ 22.0<br/>VTS &gt; 1.00"}
    C1 -- 是 --> RC["Regime C<br/>Tier 1／第 0 段探針／RS 龍頭零股／通道 4 全封鎖（既有通道 4 P0 清倉）<br/>allow_minus3x = False / allow_inverse_etf = False"]
    C1 -- 否 --> C2{"buffer &lt; -1.0%<br/>且 VIX 或 VTS 未知?"}
    C2 -- 是 --> UNK2["UNKNOWN<br/>無法排除 C，不得判 B"]
    C2 -- 否 --> A1{"buffer ≥ 0%?"}
    A1 -- 是 --> RA["Regime A<br/>Tier 1 開放（unlock_full_cc 視條件）<br/>allow_channel4 = not mdd_blocked and not vts_blocked"]
    A1 -- 否 --> BZ{"buffer ≥ -1.0%?"}
    BZ -- 是 --> RBS["Regime B 淺負 SHALLOW<br/>第 0 段探針/RS 龍頭零股開放、僅 -1x（PSQ/SH）<br/>allow_channel4 = not mdd_blocked and not vts_blocked"]
    BZ -- 否 --> VTSCHK{"VTS ≤ 1.00<br/>且未觸 MDD 警戒?"}
    VTSCHK -- 是 --> RBD1["Regime B 深負 DEEP（VTS ≤ 1.00 且 MDD 健康）<br/>第 0 段探針/RS 龍頭零股開放、僅 -1x（PSQ/SH）<br/>allow_channel4 = True、ch4_reduced_sizing = True（減半零股）"]
    VTSCHK -- 否 --> MDDCHK{"觸及 MDD 警戒<br/>或黃／紅燈?"}
    MDDCHK -- 是 --> RBDM["Regime B 深負 DEEP（MDD 警戒／黃紅燈）<br/>第 0 段探針/RS 龍頭零股開放、僅 -1x（PSQ/SH）<br/>allow_channel4 = False 且既有通道 4 立即 P0 強制清倉"]
    MDDCHK -- 否 --> RBD0["Regime B 深負 DEEP（VTS &gt; 1.00 且 MDD 健康）<br/>第 0 段探針/RS 龍頭零股開放、僅 -1x（PSQ/SH）<br/>allow_channel4 = False（僅封鎖新倉，既有倉免強平）"]
```

路由結果再套用收盤體制狀態（§2.4.1）。各體制的旗標一覽（即時路由）：

| 體制 | Tier 1 | 第 0 段探針 | RS 龍頭零股 | 通道 4（新倉） | −3x | 反向 ETF | −1x 區間 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| A | 開 | 關 | 關 | 開（`VTS ≤ 1.00` 且 MDD 正常時全額） | 關 | 關 | 無 |
| B 淺負（`-1.0% ≤ 緩衝 < 0%`） | 關 | 開 | 開（新倉停用，§2.12） | 開（`VTS ≤ 1.00` 且 MDD 正常時全額） | 關 | 開 | 10%～30% |
| B 深負（`緩衝 < -1.0%` 且非 C） | 關 | 開 | 開（新倉停用，§2.12） | 開減半額度（`VTS ≤ 1.00` 且 MDD 正常時 `4.0%／0.20% NAV`）；`VTS > 1.00` 關閉（既有倉免強平） | 關 | 開 | 10%～30% |
| C | 關 | 關 | 關 | 關（既有通道 4 P0 清倉） | 關 | 關 | 無 |
| UNKNOWN | 關 | 關 | 關 | 關 | 關 | 關 | 無 |

> **VTS 與 MDD 警戒附註**：`VTS > 1.00`（期限結構倒掛）、VTS 未知（fail-closed）或 `30D MDD ≤ −6.5%`（基準組；執行期讀 `guard_profile.mdd_yellow_dd`）或黃／紅燈（`YELLOW_COOLDOWN`／`RED_LOCKOUT`）**不改變** A／B 體制分類與 Tier 1／第 0 段探針／RS 龍頭零股／避險旗標本身，僅於 `route_regime` 關閉 `allow_channel4 = False`；其中**僅體制 C 或 MDD 警戒／黃紅燈**會由 `is_channel4_force_liquidate()` 觸發既有通道 4 部位立即 P0 清倉轉泊 BOXX，單純 `VTS > 1.00` 或深負 B 僅封鎖新倉（體制 A／B 下其餘通道之進場股數縮減或封鎖由資金守門與靜默防火牆另行處理，見 §2.18、§2.7）。

上表為即時路由結果，收盤狀態的收緊見 §2.4.1。遲滯警戒態時 Tier 1 與 RS 龍頭零股旗標關閉；第 0 段探針旗標沿用盤中路由（盤中單日微破時維持開放）。進場評估見 §3.5；出場、避險、CC 與 BOXX 見 §3.6；卡片見 §3.7。

### 3.2 第一層：靜默防火牆

`evaluate_silence_gate` **蒐集所有阻擋原因、不短路**；`allowed` 為「無任何原因」。

```mermaid
flowchart TD
    REQ["SignalRequest + now + SessionContext<br/>+ 總經事件 + 每日計數 + 冷卻紀錄"] --> TZ{"now 帶時區?"}
    TZ -- 否 --> ERR["拋出 ValueError<br/>（含白名單路徑）"]
    TZ -- 是 --> M3{"kind = MINUS3X_BUY<br/>且今日多單已停損?"}
    M3 -- 是 --> R1["加入原因：−3x 買入鎖定<br/>（P0 也適用）"]
    M3 -- 否 --> MDD
    R1 --> MDD{"MDD 紅燈鎖定?<br/>mdd_red_lockout 非 False<br/>且 kind ∈ 封鎖集合"}
    MDD -- 是 --> RM["加入原因：MDD 紅燈鎖定<br/>（P0 也適用）"]
    MDD -- 否 --> EV
    RM --> EV{"逃生閥封鎖?<br/>escape_valve_block 非 None<br/>且 kind ∈ 新倉集合"}
    EV -- 是 --> RE["加入原因：逃生閥封鎖說明<br/>（P0 也適用）"]
    EV -- 否 --> WL
    RE --> WL{"白名單?<br/>priority = P0 或 kind ∈ WHITELIST_KINDS"}
    WL -- 是 --> KEY
    WL -- 否 --> S1{"交易日?"}
    S1 -- 否 --> R2["原因：非交易日"]
    S1 -- 是 --> S2{"半日市?<br/>收盤 &lt; 16:00 ET"}
    S2 -- 是 --> R3["原因：半日市全日禁止新倉"]
    S2 -- 否 --> S3{"在正規時段內?"}
    S3 -- 否 --> R4["原因：非正規交易時段"]
    S3 -- 是 --> S4{"09:30-10:00 ET?"}
    S4 -- 是 --> R5["原因：開盤點差期"]
    S4 -- 否 --> S4b{"10:00-10:15 ET?"}
    S4b -- 是 --> R5b["原因：首輪例行限價執行期"]
    S4b -- 否 --> S5{"10:15-11:30 ET?"}
    S5 -- 是 --> R6["原因：動能斷層期"]
    S5 -- 否 --> MB
    R2 --> MB
    R3 --> MB
    R4 --> MB
    R5 --> MB
    R5b --> MB
    R6 --> MB
    MB["總經黑窗檢查<br/>（日曆未知 fail-closed）"] --> CB["每日 3 筆熔斷檢查"]
    CB --> CR["第 3 筆通道 4 保留檢查<br/>（P1 新倉／加碼且非 CH4）"]
    CR --> CD["冷卻檢查<br/>now &lt; until 且 rank ≤ 冷卻 rank"]
    CD --> KEY{"無任何原因<br/>且有冷卻鍵?"}
    KEY -- 是 --> NCD["放行並寫入新冷卻<br/>until = now + 60 分鐘"]
    KEY -- 否 --> END["回傳 GateDecision"]
    NCD --> END
```

白名單（`WHITELIST_KINDS`）為 `PRE_EXECUTION_REMINDER`、`SCHEDULED_EXECUTION`、`BOXX_SWEEP`、`EXIT`、`CC_CLOSE`；另外所有 P0 也視為白名單。白名單請求**略過**交易日、半日市、時段、黑窗、每日熔斷與冷卻檢查，**四條連 P0 與白名單也無法豁免的硬鎖**為：（1）`MINUS3X_BUY` 且今日多單已停損；（2）**同日停損鎖**（`daily.has_long_stopout_today is not False`，即已停損或未知）且 `kind ∈ LONG_STOPOUT_BLOCKED_KINDS`（`NEW_POSITION`、`ADD_POSITION`），涵蓋所有通道，原因為「今日多單已停損：暫停所有新倉與加碼（僅放行出場與停損預警）」；`EXIT`、`CC_CLOSE`、`CC_SELL`、`HEDGE_SWITCH` 與排程類不受此鎖影響；（3）**MDD 紅燈鎖定**（`daily.mdd_red_lockout is not False`，即為 `True` 或未知時 fail-closed）且 `kind ∈ MDD_RED_LOCKOUT_BLOCKED_KINDS`（`NEW_POSITION`、`ADD_POSITION`、`MINUS3X_BUY`、`CC_SELL`、`HEDGE_SWITCH`）。白名單中的出場、CC 平倉、排程提醒／執行與 BOXX 歸集仍於紅燈期間放行。第（4）條硬鎖為**極端防禦逃生閥**（`daily.escape_valve_block` 非 `None`，含讀取失敗）且 `kind ∈ ESCAPE_VALVE_BLOCKED_KINDS`（`NEW_POSITION`、`ADD_POSITION`、`MINUS3X_BUY`），同樣連 P0 與白名單也無法豁免，原因列即封鎖說明；`CC_SELL`、`HEDGE_SWITCH`、出場與排程類不受影響。另有 Long Call 進場窗限制：`LONG_CALL` 通道的 `NEW_POSITION` 在 10:45–11:15 ET 之外一律阻擋，連 P0 與白名單也適用（§2.31）。核心輪動卡（`SCHEDULED_EXECUTION`，體制 C 為 `EXIT`）與歸集卡（`BOXX_SWEEP`）不屬新倉類型，不受上述硬鎖；MDD 紅燈與逃生閥對核心配置的限制由輪動決策服務處理（§2.26）。

**Long Call 例外**：上圖「10:15-11:30 ET?」之外，`LONG_CALL` 通道的 P1 新倉在 10:45–11:15 ET 不加入動能斷層期原因，窗外則另加「Long Call 新倉僅限進場窗」（見 §2.31）。

### 3.3 附錄 A：狀態表（`push_engine_state.py`）

十三張表中，十二張帶 `mode`（`DRY_RUN`｜`LIVE`），排程執行層（`push_engine_dry_run.py`）之狀態寫入維持既有 `DRY_RUN` 命名空間（並同步以 `push_live_*` 去重鍵派發即時私訊）；另 `CcCloseSchedulerCog`、T+1 同日停損鎖與 `Minus3xLiveSchedulerCog` 寫入 `LIVE`（`ACTION_CC_CLOSE`／`ACTION_MINUS3X_LIQUIDATE` 排程與 `daily_state`）。同日停損旗標是例外：寫入各自命名空間，但推播引擎每日計數與 T+1 一律以 `has_long_stopout_any_mode(user_id, session_date)` 跨 `DRY_RUN`／`LIVE` 讀取（任一列有旗標即視為已停損；讀取失敗拋出，呼叫端 fail-closed）；`push_engine_dry_run_log` 沒有 `mode` 欄（每一列都是診斷稽核紀錄）：

| 表 | 主鍵／唯一鍵 | 用途 |
| :--- | :--- | :--- |
| `push_engine_daily_state` | (user_id, mode) | 每日計數：`active_trades_today`、`has_long_stopout_today` |
| `push_engine_positions` | (user_id, mode, symbol) | 引擎持倉與所屬通道（CH1／STAGE0／RS_LEADER／CH4）、階段、突破牆；遷移 v107 起另有 `ch4_path`、`stop_price`、`call_wall_at_entry`、`put_wall_at_entry`、`entry_low`、`source`、`entry_card_id`、`breakeven_notified_date`（§3.8.1）；遷移 v117 起另有 `ema21_reminder_streak_start`（只由 `set_ema21_reminder` 寫入）與 `ema21_exempt_through`（只由 `set_ema21_exempt_through` 寫入）；遷移 v118 起另有 `partial_profit_notified_date`（只由 `mark_partial_profit_notified` 寫入，§2.28）；遷移 v119 起另有 `space_exhausted_streak`、`space_last_eval_date`（`set_space_evaluation`）、`space_notified_date`（`mark_space_notified`，重新起算或歸零時由 `set_space_evaluation` 清除）、`ema8_below_streak`、`ema8_eval_date`（`set_ema8_below_streak`），§2.29；持倉同步皆不覆寫 |
| `push_engine_rule_activation` | (mode, rule_key) | 規則啟用的交易日（`TIER1_EMA_EXIT`），首次寫入為準（遷移 v117，§2.14） |
| `push_engine_cc_flags` | (user_id, mode, symbol) | 各標的是否有進行中的備兌買權 |
| `push_engine_cooldown` | (user_id, mode, cooldown_key) | 冷卻階級與到期時間（UTC） |
| `push_engine_scheduled_actions` | UNIQUE (user_id, mode, symbol, action_kind, execute_trade_date) | 排程動作佇列（含 `MINUS3X_LIQUIDATE`、`BREAKDOWN_EXECUTE`、`CC_CLOSE`、`CH4_TIME_STOP`、`LONG_CALL_CLOSE`），狀態 PENDING／REMINDED／EXECUTED／CANCELLED |
| `push_engine_dry_run_log` | id | 乾跑決策日誌（一律寫入，保留 90 天）：事件種類、通道、標的、優先級、體制、判定、原因 JSON、附帶資料 JSON |
| `push_engine_opex_reeval` | (mode, symbol, week_key) | OpEx 後重估清單，狀態 PENDING／ARCHIVED／DONE／EXPIRED（遷移 v101，§2.20） |
| `push_engine_sto_caps` | (mode, symbol, expiry, strike, opt_type) | STO 物理封頂 DTE 三分桶與兩階段驗證狀態（`WEEKLY_PIN_NOISE`／`INTRAWEEK_PRESSURE`／`PROVISIONAL_CAP_WARNING`／`PENDING_NEXT_DAY_OI`／`CONFIRMED_HARD_CAP`／`CLEARED`；遷移 v103，§2.22） |
| `push_engine_ch4_meta` | (user_id, mode, symbol) | 通道 4 持倉中繼資料：`stop_price`、`breakeven_locked`、`high_price_bridge`、`catalyst_summary`（遷移 v103，§2.23） |
| `push_engine_entry_cards` | UNIQUE (user_id, mode, symbol, channel, stage, sent_trade_date) | P1 進場卡帳本：`channel`（CH1／STAGE0／RS_LEADER／CH4）、`stage`、`ch4_path`、`source`（`ENGINE_P1`｜`T1_P1`）、進場價、停損價、股數、進場時 Call／Put 牆、突破牆、進場低點、`consumed_at`（遷移 v107，§3.8.1）；加碼判定以 `entry_card_id` 讀首批卡、以 `get_ch1_add_on_cards` 讀其後的第 2／3 段卡（§2.27） |
| `push_engine_gap_washout` | (user_id, mode, symbol) | 盤前跳空洗盤追蹤：`trade_date`、`trigger_price`、`premarket_price`、`state`（`DETECTED`／`EXIT_ADVISED`／`PENDING_REHANG`／`RESOLVED`）、`updated_at`（遷移 v120，讀寫於 `database/gap_stop_state.py`，§2.30） |
| `push_engine_long_call_state` | 未結案列 UNIQUE (user_id, mode, contract) | Long Call 出卡與持倉狀態、凍結失效線、分批日、平倉指示送達與待補發紀錄（遷移 v122／v123／v125，讀寫於 `database/long_call_state.py`，§2.31） |

**惰性每日重置**：呼叫端傳入 ET 的 `session_date`。讀取時若存列的 `trade_date` 與 `session_date` 不同，回傳 0／False；寫入以 UPSERT 同步重置另一欄位（`claim_active_trade`／`increment_active_trades` 跨日重置計數為 1 並清除停損旗標；`release_active_trade` 只扣當日列且不低於 0；`mark_long_stopout` 跨日重置計數為 0）。沒有定時重置工作。

時間欄位為 UTC `YYYY-MM-DD HH:MM:SS`，交易日為 ET `YYYY-MM-DD`，標的一律大寫儲存。寫入一律經 `database.connection` 的單一寫入者；讀取使用 `get_read_connection()`。乾跑日誌寫入失敗只記錄 log、不中斷主流程。前六張表的遷移為 v100（`v100_add_push_engine_state.py`），重估清單表為 v101（`v101_add_t1_metrics_and_opex_reeval.py`），STO 物理封頂與通道 4 中繼資料表為 v103（`v103_add_sto_cap_and_ch4_state.py`），進場卡帳本與 `push_engine_positions` 新欄位為 v107（`v107_push_engine_position_sync.py`；建表用 `CREATE TABLE IF NOT EXISTS`，`ALTER TABLE ADD COLUMN` 在 `migrate_data` 內逐欄檢查後執行，可重複執行）；啟用日表、提醒段落與豁免確認日欄位為 v117（`v117_add_tier1_ema_exit_state.py`，同樣逐欄檢查、可重複執行）；部分停利已通知日欄位為 v118（`v118_add_partial_profit_state.py`）；空間耗盡與 8 EMA 連續天數欄位為 v119（`v119_add_space_exhaustion_state.py`，逐欄檢查、可重複執行）。

**核心輪動狀態**（遷移 v114，不屬上表、無 `mode` 欄，讀寫於 `database/core_rotation_state.py`）：`regime_intraday_c`（主鍵交易日，盤中出現體制 C 的日期）、`core_rotation_daily`（主鍵 (user_id, trade_date)，狀態 `CLAIMED`／`SENT`、目標識別、是否受阻、計畫 JSON）。`trade_date` 必須是純 `date`（傳入 `datetime` 會拋 `TypeError`，避免帶時間的字串繞過每日一筆）。兩張表由推播引擎的核心輪動階段寫入（§2.26）。計畫 JSON（`plan_json`）格式為 `{"v": 2, "quantities": {"BOXX", "SPY", "QQQ"}, "sellable": {同三檔，可賣股數或 null}, "blocked": [因 CC 鎖定受阻的代號], "orders": [{"symbol", "side", "shares"}]}`：`quantities` 是出卡當時的持股（空頭為負），不含淨值、現金與價格；舊版 `v: 1`（無 `sellable`／`blocked`）仍可讀。另有欄位 `user_settings.tactical_buffer`（手動戰術緩衝，NULL 即關閉，預設關閉，於 `/settings` 的「🛟 戰術緩衝」切換）。相關 `kv_cache` 鍵（目標追蹤、資金帳本、歸集紀錄）見 §2.26 與 §2.16。

### 3.4 附錄 B：排程時刻對照（UTC+8 ↔ ET）

規格中的節點皆為**固定 ET 時間**；UTC+8 為換算結果：美東冬令（EST）時 UTC+8 = ET + 13 小時，夏令（EDT）時 UTC+8 = ET + 12 小時。「+1」表示 UTC+8 的隔日。

| 節點 | ET（固定） | UTC+8 冬令 | UTC+8 夏令 | 說明 |
| :--- | :--- | :--- | :--- | :--- |
| 盤前 STO OI 驗證 | 08:45 | 21:45 | 20:45 | `pre_market_risk_monitor` 呼叫 `run_preopen_sto_oi_verification`（階段 2b：驗證 `PENDING_NEXT_DAY_OI`；避開 03:00–04:00 ET 維護窗） |
| 盤前跳空判定 | 09:22:30、09:27:30 | 22:22、22:27 | 21:22、21:27 | 既有 5 分鐘 tick 上的條件（開盤前 10 分鐘內）；暫撤停損指引與資料缺失提醒（§2.30） |
| 開盤 | 09:30 | 22:30 | 21:30 | `SESSION_OPEN_ET`，開盤價差期起點 |
| 執行前提醒 / CC 平倉預告 | 09:55（CC 09:55–10:00） | 22:55（22:55–23:00） | 21:55（21:55–22:00） | `PRE_EXECUTION_REMINDER_ET` / `CC_CLOSE_REMINDER_WINDOW_ET`（含通道 4 T+3 預備提醒、跳空洗盤首根 15 分 K 確認，§2.30） |
| 執行 / CC 平倉執行 | 10:00（CC 10:00–10:15） | 23:00（23:00–23:15） | 22:00（22:00–22:15） | `EXECUTION_ET` / `CC_CLOSE_EXECUTION_WINDOW_ET`（含 `ACTION_CH4_TIME_STOP` 執行與隔夜停損單稽核，§2.30）；開盤價差期終點、首輪例行限價執行期起點 |
| 開盤價差期 | 09:30–10:00 | 22:30–23:00 | 21:30–22:00 | `OPEN_SPREAD_WINDOW_ET`，禁止新倉 |
| 首輪例行限價執行期 | 10:00–10:15 | 23:00–23:15 | 22:00–22:15 | `FIRST_ROUND_EXECUTION_WINDOW_ET`，僅放行白名單排程執行，禁止新倉 |
| 動能缺口期 | 10:15–11:30 | 23:15–00:30（+1） | 22:15–23:30 | `MOMENTUM_GAP_WINDOW_ET`，禁止新倉（`LONG_CALL` 通道 P1 新倉於 10:45–11:15 ET 例外，§2.31） |
| 確認期 | 11:30–15:20 | 00:30–04:20（+1） | 23:30–03:20（+1） | `CONFIRMATION_WINDOW_ET`，允許新倉 |
| 尾盤期 / 通道 4 總經尾盤平倉 | 15:20–15:40 | 04:20–04:40（+1） | 03:20–03:40（+1） | `TAIL_WINDOW_ET`（`NODE_CH4_TAIL_MACRO` 檢查總經 Tier-1 前夕未保本平倉；`tail_confirm_window_utc8_label`） |
| 尾盤核心（常規日） | 15:30 | 04:30（+1） | 03:30（+1） | `TAIL_CORE_ET`；等於收盤前 30 分 |
| CC 平倉預掃（常規日） | 15:50 | 04:50（+1） | 03:50（+1） | `CcCloseSchedulerCog` 收盤前 10 分預掃 |
| 收盤 | 16:00 | 05:00（+1） | 04:00（+1） | `REGULAR_CLOSE_ET` |
| 盤後掃描（常規日） | 16:15 | 05:15（+1） | 04:15（+1） | `POST_CLOSE_SCAN_ET`；等於收盤後 15 分（含 MDD 收盤判定、CC 盤後掃描、`NODE_CH4_VERIFY` T+3 排程、`NODE_POS_VERIFY` 追蹤持倉檢核與 Tier 1／Tier 2 日線 8／21 EMA 出場（視窗 15 分鐘，最後一輪送資料缺漏提醒）與 `NODE_STO_VERIFY` 階段 2a 複核及週五解鎖；另含停損單收盤後複查，§2.30） |
| CC 盤後掃描截止 | 20:00 | 09:00（+1） | 08:00（+1） | `CcCloseSchedulerCog._SCAN_DEADLINE_ET`；缺報價重試上限 |
| 半日市交易時段 | 09:30–13:00 | 22:30–02:00（+1） | 21:30–01:00（+1） | 收盤 < 16:00 ET；全日禁止新倉 |
| 半日市尾盤期／尾盤核心 | 12:20–12:40／12:30 | 01:20–01:40（+1）／01:30（+1） | 00:20–00:40（+1）／00:30（+1） | 收盤 13:00 − 40～20 分（通道 4 總經尾盤視窗）／收盤 − 30 分 |
| 半日市盤後掃描 | 13:15 | 02:15（+1） | 01:15（+1） | 收盤 13:00 + 15 分 |

視窗皆為半開區間 $[\text{start}, \text{end})$。`utc8_window_label` 依日期自動判斷冬令或夏令並產生標籤。

### 3.5 第三層：Tier 1／第 0 段探針／RS 龍頭零股／通道 4 進場評估

四個評估器共用 `EntryEvaluation` 回傳型別，狀態為 `ENTRY`（可進場）、`WATCH`（RS 龍頭零股的逼近觀察，或 Tier 1 的回踩埋伏／即期釘住觀察）、`VETOED`（有鎖未過）、`BLOCKED`（體制、時窗、持倉、總經縮窗等前置條件不成立）。ENTRY 的優先級為 P1，WATCH 為 P2。差別在於如何累積原因：

- Tier 1：BLOCKED 檢查通過後，**累積所有**否決原因（共通否決、偽突破鎖、牆距鎖、風險鎖與各段專屬鎖）。無原因為 `ENTRY`；原因全屬幾何類（第一、二段）時依 §2.19／§2.20 可能改判回踩 `ENTRY` 或 `WATCH`；其餘 `VETOED`。第一段可套用慢牛豁免（§2.18）。
- 第 0 段探針：先累積 BLOCKED 原因；資料有效性失敗（價格、NAV、ATR 無效或持倉佔比無效）時**立即回傳** VETOED；其後的鎖 1、2、3 與 R/R、部位大小累積後統一判定。
- RS 龍頭零股：依序判斷、**遇到第一個失敗即回傳**（只有共通否決會一次回傳多條原因）。
- 通道 4：先檢查體制（僅體制 A 與體制 B 淺負）、MDD 清倉門檻與已持倉上限（最多 1 檔），再檢查總經縮窗黑窗（任一失敗皆 `BLOCKED`）；通過後檢查現價／NAV 並累積共通否決（價基 Max Pain 偏離 $\le 18\%$；路徑 A／B 在現價 $\le$ 20 日低點 $\times 1.12$ 時 $\le 22\%$，見 §2.9）、准入路徑（路徑 B 雙週期共振優先、否則路徑 A 日線動能；催化劑僅標註；路徑 C 見 §2.23 第 6 點）、鎖 2（Flip、15m $> 0$、VWAP）、鎖 3（空間 $\ge 2.0\%$ vs 確認 STO 硬封頂）與停損寬度（$\le 8.5\%$）；全部通過後計算 3-min 零股數（$< 1$ 股即 `VETOED`）。

#### Tier 1 流程

```mermaid
flowchart TD
    I1["evaluate_channel1(inputs, regime, now, strict_mode)"] --> B1{"Regime A<br/>且 allow_channel1?"}
    B1 -- 否 --> X1["BLOCKED：僅限體制 A"]
    B1 -- 是 --> B2{"在 11:30-15:20 ET?"}
    B2 -- 否 --> X2["BLOCKED：不在進場時窗"]
    B2 -- 是 --> B3{"held_stage ∈ {None, 0, 1, 2}?"}
    B3 -- 否 --> X3["BLOCKED：已滿倉或段位無效"]
    B3 -- 是 --> V0["共通否決 CH1<br/>財報／資料新鮮度／價基 Max Pain 偏離 ≤ 15%"]
    V0 --> V1["偽突破鎖<br/>現價 ≤ 鎖定牆 且 Skew 百分位 &gt; 90<br/>（第三段不套用；豁免見 §5.2）"]
    V1 --> V2["牆距鎖：到牆或 STO 上限空間 ≥ 1.5%<br/>(慢牛豁免 1.0%) 且報酬 &gt; 0"]
    V2 --> V3["風險：ATR15 與結構失效線須存在、風險 ≤ 8% 現價<br/>全三段：現價 &gt; 個股 Flip；現價 ≥ VWAP（缺失即否決）；選填 15m &gt; 0／無重倉 Put BTO"]
    V3 --> ST{"目標段位"}
    ST -- "第一段" --> S1["W、3D、D、65m &gt; 0<br/>UOA 掃單階梯<br/>R/R ≥ 1.50（嚴格 2.20，豁免 0.60）<br/>0→1 鎖（僅 held_stage = 0）"]
    ST -- "第二段" --> S2["帶量突破原牆、原牆翻支撐<br/>新牆 &gt; 原牆 且 &gt; 現價<br/>現價 &gt; 原牆、R/R ≥ 2.20<br/>D &gt; 0 且淺藍擴張<br/>1→2 鎖"]
    ST -- "第三段" --> S3["現價 &lt; 新牆 × 0.995<br/>2→3 鎖（總均價、合併停損 ≤ 8% 風險）<br/>unlock_full_cc"]
    S1 --> R1{"累積原因為空?"}
    S2 --> R1
    S3 --> R1
    R1 -- 否 --> G{"原因全屬幾何類<br/>且為第一／二段?"}
    G -- 否 --> VT["VETOED"]
    G -- 是 --> PN{"即期釘住狀態"}
    PN -- NOISE --> WP["WATCH：PIN_NOISE"]
    PN -- UNKNOWN --> VT
    PN -- "CLEAN／NOT_APPLICABLE" --> RT{"回踩判定<br/>(第一段 strict 不適用)"}
    RT -- ENTRY --> ER["ENTRY P1：RETEST"]
    RT -- AMBUSH --> WA["WATCH：RETEST_AMBUSH"]
    RT -- NONE --> VT
    R1 -- 是 --> EN["ENTRY P1<br/>原通道股數（段位上限）<br/>出卡股數與停損見 §2.27"]
```

#### 第 0 段探針流程

```mermaid
flowchart TD
    I2["evaluate_channel2(inputs, regime, now)"] --> C0{"15:20-15:40 ET<br/>且 allow_channel2<br/>且未持有同標的<br/>且持有標的 &lt; 1 檔<br/>且 VTS ≤ 1.00、HY OAS 🟢／🟡、MDD NORMAL?"}
    C0 -- 否 --> X4["BLOCKED（原因一併列出）"]
    C0 -- 是 --> C1["共通否決 STAGE0<br/>價基 Max Pain 偏離 ≤ 15%"]
    C1 --> C2{"價格／NAV／ATR／持倉佔比有效<br/>且現價、NAV、ATR1D &gt; 0?"}
    C2 -- 否 --> X5["VETOED（立即回傳）"]
    C2 -- 是 --> L1["鎖 1：W &gt; 0 或週線 RSI ≤ 30<br/>且非基本面爆雷"]
    L1 --> L2["鎖 2：殺幅 ≥ 1.2×ATR1D<br/>且觸及支撐"]
    L2 --> L3["鎖 3：尾盤反轉 K<br/>且現價 ≥ 當日 VWAP"]
    L3 --> RR["否決用停損 = min(低點, 射程內 LVN 下緣) × 0.98<br/>寬度 ≤ 8.0%；反彈 R/R ≥ 1.50<br/>實際停損 = max(min(低點, 射程內 LVN 下緣), 現價 × 0.965)"]
    RR --> SZ["股數 = min(15, 單筆 2.5%, 總 2.5% 餘額, 虧損 0.2% NAV)<br/>零股允許；&lt; 1 股否決"]
    SZ --> R2{"累積原因為空?"}
    R2 -- 否 --> VT2["VETOED"]
    R2 -- 是 --> EN2["ENTRY P1 第 0 段<br/>出卡股數見 §2.27（停損沿用）<br/>附「零股不得開 CC 或 −3x」"]
```

#### RS 龍頭零股流程

```mermaid
flowchart TD
    I3["evaluate_channel3(inputs, regime, now)"] --> D0{"allow_channel3?<br/>且無 RS Leader 持倉?"}
    D0 -- 否 --> X6["BLOCKED"]
    D0 -- 是 --> D1{"現價有效?<br/>W／3D／D 動能皆 &gt; 0?<br/>原 CallWall 有效?"}
    D1 -- 否 --> X7["VETOED"]
    D1 -- 是 --> D2{"放量突破<br/>且現價 &gt; 原 CallWall?"}
    D2 -- 否 --> D3{"低於原牆 0 ~ 2.0%?"}
    D3 -- 是 --> D3V{"共通否決 RS_LEADER<br/>通過?"}
    D3V -- 否 --> X11["VETOED"]
    D3V -- 是 --> W3["WATCH P2（任何時間皆可）"]
    D3 -- 否 --> X8["VETOED：尚未突破"]
    D2 -- 是 --> D4{"在 11:30-15:20 ET?"}
    D4 -- 否 --> X9["BLOCKED：不在時窗"]
    D4 -- 是 --> D5{"新 CallWall &gt; 原牆<br/>且 &gt; 現價?"}
    D5 -- 否 --> X10["VETOED"]
    D5 -- 是 --> D6["共通否決 RS_LEADER<br/>Max Pain ≤ 25%"]
    D6 --> D7["風險 = max(2×ATR15, 2%×現價) ≤ 10%<br/>原通道股數 = min(10% NAV, 1% NAV 風險)"]
    D7 --> E3["ENTRY P1（股數 ≥ 1，否則 VETOED）<br/>出卡股數與停損見 §2.27"]
```

#### 通道 4 流程

```mermaid
flowchart TD
    I4["evaluate_channel4(inputs, regime, now)"] --> G0{"allow_channel4 為真<br/>（Regime A/B 淺負全額、或深負 B 且 VTS ≤ 1.00 減半）<br/>且未觸 MDD ≤ -6.5% 且未持有其他通道 4?"}
    G0 -- 否 --> XB["BLOCKED（含深負 B／VTS &gt; 1.00／MDD 強平提示）"]
    G0 -- 是 --> G1{"總經黑窗檢查<br/>Tier-1 T-8h 封鎖；T-48h~T-8h 須 4 項豁免"}
    G1 -- 否 --> XB
    G1 -- 是 --> G2["共通否決 CH4：財報 0–3 日（≈72h，僅通道 4）／GEX 新鮮／價基 Max Pain 偏離 ≤ 18%（近 20 日低點 ≤ 22%）"]
    G2 --> P4{"准入路徑判定"}
    P4 -- "路徑 B（優先）：短線雙週期反轉共振<br/>65m &gt; 0 &amp; 15m &gt; 0<br/>(CH4_DUAL_RESONANCE)" --> L42["鎖 2：現價 &gt; Flip &amp; 15m &gt; 0 &amp; 現價 ≥ Session VWAP"]
    P4 -- "路徑 A：日線動能<br/>D &gt; 0（或 D &lt; 0 且 Golden／收斂）&amp; 15m &gt; 0 &amp; 現價 ≥ VWAP<br/>(免催化劑；催化劑僅標註)" --> L42
    P4 -- "兩路徑皆未達" --> VT4["VETOED"]
    L42 --> L43["鎖 3：min(DTE≥5 CallWall, CONFIRMED_HARD_CAP) 空間 ≥ 2.0%<br/>（路徑 A／B 皆須至第一道目標牆 R/R ≥ 1.00x）"]
    L43 --> L44["停損 = max(1.5×ATR15, 2.5%×S, S - 失效線) ≤ 8.5%<br/>Tick 量化至 $0.01"]
    L44 --> R4{"累積原因為空?"}
    R4 -- 否 --> VT4
    R4 -- 是 --> SZ4["零股計算：全額 6% / 0.30% NAV；<br/>深負 B VTS ≤ 1.00 減半 4.0% / 0.20% NAV"]
    SZ4 -- "&lt; 1 股" --> VT4
    SZ4 -- "≥ 1 股" --> EN4["ENTRY P1（零股禁 CC / 禁 -3x；共振標註 CH4_DUAL_RESONANCE）<br/>出卡股數與停損見 §2.27"]
```

**路徑 C 前置（不在上圖）**：現價 $> \$450$ 時，自選掃描先呼叫 `evaluate_channel4_path_c`（§2.23 第 6 點），`ENTRY` 即取代上圖的路徑 A／B 評估，其餘（含載入失敗與未准入）回到上圖；路徑 C 不新增時間窗，於既有確認期 11:30–15:20 ET 內另以 10:45 ET（開盤後 75 分鐘）為最早評估時刻。

**翻多前哨：排程優先與 P2 觀察卡**：任一自選標的快照命中 `pre_flip_watch`（現價在有效 Gamma Flip 下方不到 1.5% 且日線動能 > 20）即記入當日記憶體池。池內標的不受 15 分鐘評估間隔限制、排在每輪最前（最多 `PREFLIP_MAX_SYMBOLS_PER_TICK` = 3 檔，最久未評估者先），一般輪轉保留至少一半名額；Skew 節流與評估間隔脫鉤：`SKEW_REFRESH_INTERVAL` = 30 分鐘內每檔至多完整重算一次（一般輪轉與翻多前哨快速重估共用此節流），其餘評估沿用同日上次完整評估的百分位與來源，無值即缺值、fail-closed，避免灌入 `sentiment_history`；池內標的於確認期評估時若不再符合 `pre_flip_watch`（現價不在有效 Gamma Flip 下方不到 1.5%，或日線動能不再 > 20）即移出，或自最近一次命中起 60 分鐘（`PREFLIP_POOL_TTL`）未再次命中即過期；確認期評估到現價站上 Flip 後移出（即使日線動能缺值）；資料缺漏者（現價或有效 Flip 缺值、非有限值或 ≤ 0，或未站上 Flip 且日線動能缺值）留在池內，待 60 分鐘逾時移出；換日清空。通道 4 仍只經既有評估路徑與閘門，沒有新的准入規則。

**翻多前哨 P2 「蓄力強勢股觀察」卡**：除排程優先外，命中 `pre_flip_watch` 且**即時體制允許通道 4**（`regime.allow_channel4 is True`）時，另對每位觀察該標的的使用者推播一張 `[P2 蓄力強勢股觀察] 標的`（`build_preflip_watch_card`；現價、有效 Gamma Flip、下方距離 < 1.5%、日線動能 $D >$ +20；說明供通道 4 路徑 B 追蹤、僅觀察排序、不放寬任何進場或停損門檻、不下單）。每人每標的每日一張（鍵 `日期:使用者:標的`，僅在閘門放行後記入）、去重鍵 `push_live_preflip_p2_{user_id}_{symbol}_{date}`、頻道 `push_engine_p2_watch`、不計入每日 3 筆額度；現價或有效 Flip 為缺值（`None`）時發送端直接靜默返回；現價、Flip 經 `pre_flip_watch` 以「有限且 $> 0$」檢查，日線動能 $D$ 須為有限值，任一不符（含 NaN／inf、非正值、$D$ 缺失）即不命中，發送端同樣靜默返回，非有限值不會進入 `build_preflip_watch_card`；該函式內的 `CardRefused` 檢查僅是防禦性防線。同樣經靜默防火牆（P2 受冷卻、時段與黑窗等規則約束）。

### 3.6 第四層：出場、避險、CC 與 BOXX

Tier 2 引擎持倉與 Tier 1 引擎持倉（`CH1`／`RS_LEADER`／`CH4`）在下列出場之外另有日線 8／21 EMA 出場（`evaluate_tier2_ema_exit`，盤後驗證節點，啟用日、分流、優先序與重試見 §2.14）；Tier 2 另不出 CC 賣出卡（§2.15）。

停損已保護本金的 Tier 1 部位另有盤後部分停利建議（建議賣出 1/3，不是出場指示、不排程），排在所有出場檢核之後且出場一律優先，見 §2.28。空間耗盡的「優先輪動候選」通知不是出場指示、不排程，次日有清倉排程時不發，見 §2.29。

出場卡的送達確認、重試與「先平倉 Covered Call」提醒是接線層行為，規則見 §2.14；`prepend_cc_line`／`strip_cc_reason`（`exits_positions.py`）只做文字組裝。

第四層全部為純函式，回傳 `ExitDecision`（欄位：`symbol`、`action`、`priority`、`should_act`、`reasons`、`notes`、`red_line`、`schedule_next_day`）或專屬結果型別。**不動作的決定一律 `should_act = False`、`priority = "NONE"`**（不是 P0／P1／P2），因此不能出卡（見 §3.7）。各規則的公式與門檻見 §2.13～§2.17，本節只描述流程。

**尾盤確認與其他持倉出場**：

```mermaid
flowchart TD
    T0["evaluate_tail_confirmation<br/>(symbol, channel, 收盤價, 負 GEX PutWall, 突破牆, D 動能)"] --> T1{"收盤價有效?<br/>(有限且 &gt; 0)"}
    T1 -- 否 --> TH["不動作 priority = NONE"]
    T1 -- 是 --> T2{"收盤 &lt; 負 GEX PutWall<br/>或 (RS_LEADER 且 收盤 &lt; 突破牆)?"}
    T2 -- 否 --> TH
    T2 -- 是 --> T3["ROTATE_TO_BOXX P0<br/>D 動能 &lt; 0 加註「動能加速轉空」"]
    T3 --> SG["靜默防火牆：EXIT 為白名單<br/>（−3x／停損／紅燈硬鎖不涵蓋 EXIT）"]
```

其餘持倉出場（體制 C 的 RS 龍頭零股清倉、第 0 段時間停損、盤後破底、停損觸價偵測，以及通道 4 之 `evaluate_ch4_breakeven_lock`、`evaluate_ch4_time_stop`、`evaluate_ch4_regime_or_mdd_exit` 與總經前夕 `evaluate_ch4_macro_overnight_flatten`）判定邏輯見 §2.14 與 §2.23；盤後破底、−3x 清倉與通道 4 T+3 時間停損（`ACTION_CH4_TIME_STOP`）觸發時 `schedule_next_day = True`，意指次日 09:55 ET 重推提醒、10:00 ET 開盤穩定後無條件執行（排程動作種類 `ACTION_BREAKDOWN_EXECUTE`、`ACTION_MINUS3X_LIQUIDATE`、`ACTION_CH4_TIME_STOP`，見 §4）。線上執行現況：−3x 無條件清倉（`ACTION_MINUS3X_LIQUIDATE`）由 `Minus3xLiveSchedulerCog` 於 `MODE_LIVE` 排程並經 `push_engine_p0_risk` 即時推播；通道 4 T+3 排程（`ACTION_CH4_TIME_STOP`）、體制 C／MDD／保本卡（依路徑 +2.5%／+3.0%）／總經尾盤平倉，以及追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`）之體制 C RS 龍頭零股清倉（`_evaluate_rs_leader_regime_c_positions`）、尾盤確認（`_pos_tail_node`，`evaluate_tail_confirmation`）與盤後第 0 段時間停損／破底排程（`_pos_verify_node`，`evaluate_stage0_time_stop`、`evaluate_post_close_breakdown` 與次日 `_execute_action` 執行 `ACTION_BREAKDOWN_EXECUTE`）均已由 `PushEngineDryRunCog` 接線執行，狀態表寫入 `DRY_RUN` 命名空間並同步透過 `notify()` 派發 LIVE 私訊（`push_engine_p0_risk`，`push_live_*` 去重；見 §3.8 與 `docs/platform/08`）。

**體制 C 下游分派**（`dispatch_regime_c`）：

```mermaid
flowchart TD
    H0["dispatch_regime_c(持倉清單, 今日多單停損)"] --> H1{"今日多單停損<br/>明確為 False?"}
    H1 -- 否（True、None 或未知值） --> B1["BLOCKED_STOPOUT<br/>嚴禁 −3x；配置依輪動卡"]
    H1 -- 是 --> H2{"有多單或股數未知<br/>且無 ≥ 100 股核心倉?"}
    H2 -- 是 --> B2["ODD_LOT_ONLY<br/>無需另行對沖、不得追空<br/>（股數未知時先核對持股）"]
    H2 -- 否 --> H3{"有 ≥ 100 股核心倉?"}
    H3 -- 是 --> B3["CORE_HEDGE<br/>非長期持有個股依輪動卡出清<br/>可自行評估 Protective Put"]
    H3 -- 否 --> B5["NO_LONG<br/>目前無多頭持股<br/>配置依輪動卡"]
```

- **股數處理**：持倉股數須為非負的整數值；NaN、負值、小數一律視為「未知」：沒有核心倉時進入 `ODD_LOT_ONLY`（附「資料未知：先核對持股」），有核心倉時 `CORE_HEDGE` 附「資料無效：部分持倉股數未知，請先核對持股」。明確的 0 股代表空手，不計入多單。
- **`has_long_stopout_today` 只有明確為 `False` 才往下判斷**；`None`、`True` 或其他未知值一律視為已停損而進入 `BLOCKED_STOPOUT`（fail-closed），與靜默防火牆的 −3x 買入停損鎖（§3.2）呼應。
- **CC 紅字**（`red_line`）：候選為「股數 ≥ 100 的核心持倉」與「股數未知的持倉」（排除通道 4 或 `allow_covered_call = False` 者）；其中任一檔的 `has_active_cc` 不是明確的 `False`（即為 `True` 或 `None`）時，紅字為「須先平倉／買回該口 Covered Call 釋放現貨，始得賣出該批現股」。此規則對 `BLOCKED_STOPOUT`、`ODD_LOT_ONLY`、`CORE_HEDGE` 三個分支都生效（`ODD_LOT_ONLY` 沒有核心倉，故只有股數未知的持倉會觸發）；`NO_LONG` 沒有候選持倉，紅字恆為 `None`。**通道 4 隔離**：`HoldingView` 若為 `channel="CH4"` 或 `allow_inverse_3x=False`（`_is_ch4_holding`），無論股數是否達 100 股，皆排除於 `CORE_HEDGE` 核心倉認定與 `evaluate_cc_sell` 之外，並於分派訊息附註立即清倉轉泊 BOXX（嚴禁 −3x 對沖）。
- **`NO_LONG`** 在沒有任何多單、也沒有股數未知持倉（含持倉清單為空）時成立，內容為「目前無多頭持股」加配置目標與輪動卡說明。

**CC 與 BOXX**：`evaluate_cc_sell`（P1，`CC_SELL`）與 `evaluate_cc_close`（P0，`CC_CLOSE`）的條件見 §2.15；`CC_CLOSE` 在靜默白名單內（§3.2）。BOXX 歸集見 §2.16，由排程卡呈現（§3.7）。

### 3.7 第五層：推播卡片內容與 Embed 版面

`card_payload.py` 只組裝卡片資料（`P0CardPayload`、`P1CardPayload`、`P2CardPayload`、`ScheduleCardPayload`），不依賴 discord 套件、不做 I/O；`push_engine_embeds.py` 把卡片資料轉成 `NexusEmbed`，不發送。**卡片標題由 `apply_mode_label` 加上 `[保守模式 10.0%]`／`[積極模式 16.0%]` 前綴（§2.24）；所有卡片頁尾一律為 `YYYY-MM-DD HH:MM UTC+8`**，卡文中僅有 ET 的時間另在旁加註 UTC+8 換算（冬令 = ET + 13 小時、夏令 = ET + 12 小時；只加註，不改任何排程或時間窗）。頁尾由 `format_utc8` 產生，Embed 清除預設時間戳以免顯示 UTC。自由文字中的 nan／inf 字樣一律換成「缺值」，價格缺值或非有限值顯示為「缺值」而非 nan。

| 卡片 | 建構函式 | 色彩 | 內容 |
| :--- | :--- | :--- | :--- |
| P0 緊急風控 | `build_p0_card`、`build_regime_c_card`、`build_long_stopout_card`、`build_long_stopout_lock_card` | 紅 | 標題 `[P0 緊急風控] 標的｜動作`；多頭停損觸價另有 `[P0 緊急風控] 標的｜多頭停損觸價（防雙巴鎖）` 與通用鎖卡 `[P0 緊急風控] 多頭停損鎖已啟用（防雙巴鎖）`（§2.14）（通道 4 P0 動作轉譯為「通道 4 保本鎖定」／「通道 4 T+3 時間停損」／「通道 4 強制清倉」／「通道 4 總經前夕尾盤平倉」；體制 C 為 `[P0 緊急風控] 體制 C｜分支`）；紅字（若有，或通道 4 P0 預設紅字 `_CH4_P0_ACTION_META`）置於描述首行，其後為原因與備註條列 |
| P1 准入買點 | `build_p1_card` | 綠 | 固定六項：標的與階段、資金調度、硬停損單規格、實算盈虧比與最大虧損、合規確認標籤、微觀結構與委託單調校 |
| P1 CC 賣出 | `build_cc_sell_card` | 綠 | 同為六項，但為 CC 專屬欄位：標的與動作、原因、先撤停損、備註、合規檢核、微結構；紅字取自決策的 `red_line`，決策未帶時退回「先撤該批百股 STOP MARKET」 |
| P2 觀察 | `build_p2_card`、`build_preflip_watch_card` | 黃 | 僅提示、不下單。`build_preflip_watch_card` 為「[P2 蓄力強勢股觀察]」（§3.5）。`RETEST_AMBUSH` 為「[P2 回踩埋伏預熱]」（限價區、預估 R/R 與門檻、距新牆空間、失效線、升級條件）；`PIN_NOISE` 為「[P2 即期週選釘住觀察]」（當週 CallWall、DTE、OI／GEX 占比、剔除週選後月線 CallWall、下週重估）；`STO_PROVISIONAL_CAP` 為「[P2 盤中 STO 暫時壓制警示]」（顯示 `PROVISIONAL_CAP_WARNING` 履約價並註明待盤後 16:15 ET（冬令 05:15／夏令 04:15 UTC+8）與次日開盤前 OI 兩階段驗證；**盤中偵測到 DTE $\ge 5$ 的暫定封頂警示時現已實際推播**，見 §3.9）；其他為「[P2 逼近觀察]」，文字取自 `notes`，缺則退回 `reasons`，再缺則為「無補充說明」 |
| 排程 | `build_schedule_card` | 資訊藍 | 例如「BOXX 資金歸集」「核心輪動指令」（Q22：中性色，不使用警示色） |

**P1 進場卡六項**：① 標的、通道（通道 4 正常顯示 `通道 4（<= 6.0%／T+3）`（擴張組 `10.0%／T+4`），若為 `ch4_reduced_sizing = True` 減半額度則依 `min(profile.ch4_max_nominal_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)` 顯示 `通道 4（<= 4.0%／T+3）`，括號內百分比為名目資金上限而非停損寬度，實際顯示值再與 §2.27 的首批、單一個股上限取小（第 ④ 項虧損上限同樣與單筆風險取小）；具高價龍頭跨通道銜接時加註 `[高價龍頭跨通道銜接]`；第 0 段探針 `STAGE0` 顯示 `第 0 段 A（超跌反轉｜軌道 2A）`；RS 龍頭零股 `RS_LEADER` 且 `stage is None` 時簡潔呈現 `{symbol}｜{channel_label}｜{priority}｜買入 {target_shares} 股`）、段位（第 0 段探針的段位已含於通道名稱、RS 龍頭零股／通道 4 無段位，均不另列）、優先級與買入股數；② 資金調度（籌資來源：使用現金與各檔賣出股數，之後限價買入，並提示下單後先更新持股與現金；籌資順序見 §2.26）；③ 成交後 30 秒內（`STOP_PLACEMENT_SECONDS`）掛 STOP MARKET 的價位與距離現價的百分比（通道 4 加註 `停損寬度 <= 8.5%`）；④ R/R 與單筆最大止損金額與佔 NAV 百分比，末尾附 §2.27 股數說明（通道 4 正常加註 `上限 <= 0.30% NAV`（擴張組 `0.60% NAV`），若為 `ch4_reduced_sizing = True` 則依 `min(profile.ch4_max_loss_pct_nav, CH4_DEEP_B_MAX_LOSS_PCT_NAV)` 顯示 `上限 <= 0.20% NAV`，並均附 `−15% 跳空損失 {金額}（{pct}% NAV）`）；⑤ 合規標籤（零股禁開 CC／禁開 −3x 或整股可評估 CC、熔斷計數 `熔斷 n/3`（本卡送出前已用筆數）、`情境 A／B`、`通道 4 保留額度：可用／已用`（缺值顯示 `未知`）、同日停損鎖、第 0 段持有 `n/1`、RS 龍頭零股持有 `n/1`、Max Pain 乖離的 PASS／FAIL；**Tier 1 另附** `MDD 等級：{標籤}`、`Tier 1 槽位 {used}/{max}`、`BOXX＋現金 {pct}%（下限 ≥ {floor}%）`（下限為當下配置目標）與 `整組計 1 筆主動交易`（今日已有主動交易時加註先更新持股與現金），中價位標的附 `中價位效率標的（$150–$265）`；**第 0 段探針／RS 龍頭零股另附** `regime_b_line` 行：`體制 B 雙軌曝險 {total}% / 22%（第 0 段探針: {c2}/1・RS 龍頭零股: {c3}/1）`；**通道 4 另附** `通道 4 持有 {ch4_count}/1`、以現價為分母的 `Max Pain 偏離 {pct}% (≤18% PASS/FAIL)`、若為雙週期反轉共振（`entry_kind == "CH4_DUAL_RESONANCE"`）則附 `短線雙週期反轉共振`（`_ENTRY_KIND_TAG`）、若 `ch4_reduced_sizing = True` 則附 `體制 B 深負減半額度`、若具橋接則附 `[高價龍頭跨通道銜接]`、若經總經縮窗放行則附 `總經尾盤淨空截止 {deadline}`）；⑥ 現價、原突破牆（通道 4 改為 `Session VWAP`；第 0 段探針 `STAGE0` 且雙牆皆無時改為 `現價`／`停損價`／`反彈目標`／`Session VWAP`）、新頂牆（通道 4 為 `上檔壓力牆`）與尾盤防守線，並於具有 STO 封頂紀錄時以 `_sto_cap_inline` 附加繁中狀態標籤（`_STO_CAP_STATUS_LABEL`）；加碼時附「先撤舊單再合併掛單一張最新總股數 STOP MARKET」。

**Tier 1 子型態**：慢牛豁免的 P1 第一項為「右側第一段慢牛豁免建倉（N 股）」（N 為 §2.27 定股股數）、回踩為「右側回踩舊 CallWall 限價切入（第 n 段）」，第五項附「慢牛豁免」／「回踩切入」；第六項在 `NOISE` 時附 Ex-Weekly 月線頂牆、`UNKNOWN` 時附「即期釘住資料未知」。

**fail-closed（`CardRefused`）**：資料不合規一律拒絕出卡而不是降級渲染。`CardRefused` 是 `ValueError` 的子類別；程式錯誤（例如 naive datetime、P1 卡項目數不是 6）仍為一般 `ValueError`。各建構函式的拒絕條件：

- `build_p1_card`：評估狀態非 `ENTRY`；進場價或停損價缺失、非有限、≤ 0，或停損價不低於進場價；目標股數 ≤ 0；優先級非 P1；資金調度的買入股數 ≤ 0、賣出 BOXX 股數為負、價格非有限或 ≤ 0；資金調度買入股數與評估目標股數不一致；慢牛豁免進場時 `stage != 1`（僅適用於第 1 段）或最大虧損佔總資產比例算不出來。
- `build_cc_sell_card`：決策 `should_act` 非真或優先級非 P1；動作不是 `CC_SELL`（嚴格比對）；零股（`is_odd_lot`）；現價非有限或 ≤ 0。
- `build_p0_card`：`should_act` 非真或優先級非 P0（因此「不動作」的 `NONE` 決定不能出卡）。
- `build_p2_card`：狀態非 `WATCH`；回踩埋伏缺計畫、限價區／失效線／R/R 缺失或非有限、限價區下緣高於舊 CallWall（`floor > prev_call_wall`）、支撐失效線不低於限價區下緣（`failure_line >= floor`）、或預估 R/R 低於門檻（`rr < threshold`）；釘住觀察的判定不是 `NOISE`；`STO_PROVISIONAL_CAP` 帶入非 `None` 且非 `"PROVISIONAL_CAP_WARNING"` 之衝突 `sto_cap_status`。
- `boxx_shares_to_fund`（籌措金額所需賣出的 BOXX 股數，無條件進位）：金額或 BOXX 價格非有限，或價格 ≤ 0；金額 ≤ 0 視為不需籌資，回 0。
- `build_regime_c_card`、`build_schedule_card` 不做拒絕，只清洗文字。

**Embed 版面**：各欄值以 `truncate_with_boundary` 截斷（P1 欄位 1,000 字、標題 256 字；P0、P2、排程 Embed 的描述 4,000 字；P1 的描述僅放紅字，不截斷）；P0 紅字以「🔴」加粗置於描述首行；P1 卡的紅字（目前只有 CC 卡帶紅字）同樣置於描述。

### 3.8 排程執行層與即時私訊派發

排程執行層（`cogs/trading/push_engine_dry_run.py`）負責於背景以固定週期輪詢（每輪第一階段為持倉同步，§3.8.1）體制與停損觸價、在盤中守護通道 4 持倉（`_phase_ch4`：體制 C／MDD $\le -6.5\%$ 強平與保本卡（依路徑 +3.0%／+2.5% 或首道 CallWall；每持倉只送一次，不鎖定，鎖定僅來自持倉同步依已登記 STOP 寫入 `push_engine_ch4_meta`）檢核）、於轉入體制 C 時評估 RS 龍頭零股 `RS_LEADER` 持倉強制退出（`_evaluate_rs_leader_regime_c_positions`）、在 ET 排程節點呼叫第四層規則（含 `NODE_POS_TAIL` 尾盤確認持倉出場檢核 `_pos_tail_node`、`NODE_CH4_TAIL_MACRO` 總經前夕可執行尾盤平倉、`NODE_POS_VERIFY` 盤後第 0 段時間停損與開倉 $\le 5$ 日破底並排程次日 `ACTION_BREAKDOWN_EXECUTE`、`NODE_CH4_VERIFY` 盤後 T+3 時間停損排程、`NODE_STO_VERIFY` 階段 2a 盤後 STO 複核與週五短週期解鎖），並在盤前 `08:45 ET`（`pre_market_risk_monitor`）無條件於交易日且 `is_memory_safe()` 時呼叫 `run_preopen_sto_oi_verification` 執行階段 2b OI 驗證。

- **即時私訊派發語意與送達後冷卻**：凡通過靜默防火牆之決策與卡片（非 −3x 排程提醒／執行，後者由 `Minus3xLiveSchedulerCog` 專責），皆透過 `_gate_and_record()` 呼叫 `services/notification_dispatcher.notify()`，以 `push_live_*` 去重鍵派發至使用者於 `/notif_settings` 啟用之頻道——P0 風控與排程提醒／執行走 `push_engine_p0_risk`（`push_live_regime_c_`、`push_live_pos_exit_`、`push_live_ch4_p0_`、`push_live_ch4_timestop_`、`push_live_action_reminder_`、`push_live_action_execution_`）、P1 進場卡走 `push_engine_p1_entry`（`push_live_ch1_p1_`、`push_live_ch2_p1_`、`push_live_ch3_p1_`、`push_live_ch4_p1_`；以及由 `IntradayScanPipeline` 收斂派發之 `push_live_t1_p1_`）、P2 觀察、BOXX 歸集與非防守的核心輪動卡走 `push_engine_p2_watch`（`push_live_core_rotation_`、`push_live_ch1_p2_`、`push_live_ch3_p2_`、`push_live_boxx_`；以及由 `IntradayScanPipeline` 收斂派發之 `push_live_t1_p2_`／`push_live_t1_fund_`）。當 `_gate_and_record()` 附帶即時私訊（`embed` 與 `notif_channel` 皆非 `None`）時，`_gate()` 以 `commit_cooldown=False` 執行，直到 `notify()` 明確回傳 `True`（確定入列）後才呼叫 `push_state.set_cooldown()` 寫入冷卻，避免使用者關閉頻道、去重命中或入列失敗時消耗冷卻窗。
- **決策日誌**：稽核紀錄一律寫入 `push_engine_dry_run_log`，沒有開關；體制列的附帶資料含 `phase`、`hysteresis_alert`、`effective_buffer_pct`、`panel_buffers`、`buffer_fail_safe_applied`；每日 03:00 ET 清理刪除交易日早於 90 天前的列。寫入失敗不阻擋即時私訊派發。重啟後由當日日誌回推體制；日誌列在 `notify()` 之前寫入，不代表已送達，故通道 4／追蹤持倉 P0 出場卡、體制 C 分派卡、+2x ETF 退出卡與通道 4 移動止盈卡，須日誌列與對應的 `push_live_*` 去重鍵（或本實例的已交付記號，§2.14）同時成立才視為已送出（重啟或換 leader 後體制仍為 C 時補派未送達者，未結案前後續盤中 tick 持續補派；去重鍵讀取失敗時本輪不出卡）。寫入範圍如下：會動作的決策（經靜默防火牆後為 `WOULD_PUSH`／`SILENCED`）；`REGIME` 列於 (regime, `unlock_full_cc`) 變動時寫入（每個交易日第一個 tick 視為新觀測，連續處於 C 的日子每日分派一次；UNKNOWN 列會寫入但不算觀測，故 C→UNKNOWN→C 不會再次分派）；同一使用者、標的、日一列 `STATE`（停損觸價）；以及 INFO 列：`OVERDUE_ACTION`、`EXIT_DATA_INVALID`、`CH4_MACRO_KEEP`、排程取消之 `EXECUTION` 列。**不寫入**：因規則條件未達的 HOLD、未變動的體制輪詢、未達門檻的 BOXX 歸集。核心輪動與歸集卡另寫 `CORE_ROTATION`／`BOXX_SWEEP` 列，送達判定依 `core_rotation_daily` 與去重鍵（§2.26）。執行期守門為本實例為 leader、`is_memory_safe()` 通過、當日為 NYSE 交易日（體制輪詢與停損觸價另須在正規交易時段內）。
- **盤中背景掃描排程開關門控（`push_engine`／`cc_close_scheduler`／`minus3x_live_scheduler`，預設皆為開啟 `True`）**：
  - `PushEngineDryRunCog`（含 `CcSellPhase` 經由 `host._all_user_ids()`）及 `Ch1DryRunPhases` 皆遵循使用者於 `/settings` 設定的 `push_engine` 盤中掃描開關：`_all_user_ids()` 透過 `services/intraday_scanner_gate.py::filter_scanner_users(ids, "push_engine")` 過濾使用者——若資料庫讀取失敗或註冊使用者清單本身為空，仍回傳 `None` 以維持 fail-closed 下一輪重試語意；僅當存在註冊使用者且全體皆已關閉 `push_engine` 時才回傳空清單 `[]` 進行早停，不觸及體制、報價或快取寫入。`_phase_stop_touches`、`_phase_reminder`、`_phase_execution` 與 `_phase_overdue` 亦會先以 `filter_scanner_users(..., "push_engine")` 過濾，對已關閉 `push_engine` 的使用者於該輪跳過且不誤標節點完成（`skipped_disabled`）。
  - 同理，`CcCloseSchedulerCog`（`cc_close_scheduler`）於 `_scan()` 抓價前以 `filter_scanner_users(..., "cc_close_scheduler")` 過濾並在 `_send_one()` 以 `is_scanner_enabled(..., "cc_close_scheduler")` 確認；`Minus3xLiveSchedulerCog`（`minus3x_live_scheduler`）於 `_all_user_ids()` 以 `filter_scanner_users(ids, "minus3x_live_scheduler")` 過濾（DB 讀取失敗回 `None` 重試，全員關閉回 `[]` 早停）並在 `_handle_one()` 確認 `is_scanner_enabled(..., "minus3x_live_scheduler")`。
  排程節點、輪詢週期、去重、失敗重試與日誌欄位等其餘內部細節，一律請見 [`docs/platform/08_scheduled_jobs_and_background_pipelines.md`](../platform/08_scheduled_jobs_and_background_pipelines.md)。

#### 3.8.1 持倉同步（`_phase_position_sync`、`services/push_engine_position_sync.py`、遷移 v107）

過去 `push_engine_positions` 沒有任何生產端寫入者，出場規則因此看不到持倉。每輪輪詢的**第一個階段**（`_phase_position_sync`，早於 `_phase_overdue`、停損觸價、體制與通道 4 守護等階段；CC 賣出階段 `_phase_cc_sell` 則排在 Tier 1 階段之後）把使用者登記的持股對齊到引擎持倉。**本階段不發送任何通知**，所有寫入都在既有的 `DRY_RUN` 命名空間；時間窗與輪詢週期**均未更動**。

**進場卡帳本 `push_engine_entry_cards`（遷移 v107）**：每張**實際交付**的 P1 進場卡寫一列（Tier 1／第 0 段探針／RS 龍頭零股／通道 4；通道 4 帶 `ch4_path`；欄位見 §3.3）。寫入發生在 `_gate_and_record(on_sent=...)` 回呼，只在卡片確定已交給 `notify()`（含 `notify()` 拋例外但 DM 可能已入列的情形）時才寫；被靜默防火牆擋下、頻道關閉或拒絕出卡者不寫。寫入失敗只記警告，不影響已送出的推播；加碼卡重試一次，仍失敗記 ERROR（§2.27）。帳本 `EntryCard` 在 `on_sent` 內才建構，建構失敗不會擋下 DM；停損價 $\le 0$ 或非有限值時存為空值。T+1 管線送達 P1 准入卡時直接寫入帳本（含停損價與股數，見 [`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md) §3.3.6）；另由同步階段自 `wall_break_t1_sent` 鏡像成 `source = T1_P1`、Tier 1 第 1 段的帳本列（唯一鍵已存在則略過）。`push_engine_positions` 另增 `ch4_path`、`stop_price`、`call_wall_at_entry`、`put_wall_at_entry`、`entry_low`、`source`、`entry_card_id`、`breakeven_notified_date` 八欄。

**歸因規則（只追蹤能對到進場卡的持股）**：對每位使用者的每檔**多頭**登記持股（排除 BOXX 與 −1x／−3x 反向 ETF），先決定進場交易日 $d_{\text{entry}}$：取 `acquired_at` 前 10 碼；無法解析、非字串或未來日期則退回目前 session 錨點日；解析出的日期若非交易日，往回找最多 10 天內最近的交易日。接著在**未消化**且 $d_{\text{sent}} \le d_{\text{entry}} \le \text{next\_trading\_day}(d_{\text{sent}})$（含端點，即送卡日與下一個交易日）的同標的帳本卡中，取 `sent_trade_date` 最近者、同日取較高 `id`，建立持倉並把該卡標記已消化。帳本只回看近 10 天。Tier 1 持倉股數增加時，另可在同窗內找段位更高的 Tier 1 卡更新 `stage`（加碼）。未消化的加碼卡在送出日與次一交易日內視為待消化，期間不再出加碼卡（§2.27）；成交後需登記持股與均價，本階段才會消化該卡。

- **沒有可歸因進場卡的持股一律不追蹤、不通知**（只在當日首次於 INFO log 記一行），因此也不會有引擎出場卡；手動買入或超過歸因窗的舊持股屬此類。
- 持倉隨登記持股更新：股數、均價；`opened_trade_date` 隨 `acquired_at` 的更正重算（可解析時）。
- **移除**：持股消失或股數 $\le 0$ 時移除該標的持倉、通道 4 中繼資料與 CC 旗標；若其進場卡仍在歸因窗內（目前 session 錨點日 $\le \text{next\_trading\_day}(d_{\text{sent}})$），則**撤銷該卡的消化標記**，讓使用者在同窗內重新買入仍可被歸因。`quantity < 0`（空頭）視為非多頭引擎持倉，已追蹤者同樣移除；`quantity` 未知（缺值／NaN）一律不動。**寫入順序**：新增／更新持倉 → 新通道 4 中繼資料 → 標記消化 → 撤銷消化 → 逐標的移除；移除時先清通道 4 中繼資料、再清 CC 旗標，**最後才刪持倉列**。因此移除中途任何一步失敗，持倉列仍在，下一輪會重新規劃同一筆移除並補完殘留清理（各步皆冪等）。
- **停損登記**：持倉 `stop_price` 取使用者登記的保護性 STOP 委託（同標的、`SELL`、`STOP`、`validity = GTC_90`、委託建立未逾 90 天、單張數量涵蓋全部持股）中**最高的停損價**；沒有則用進場卡的停損價。通道 4 的 `breakeven_locked` 僅在**已登記** STOP 停損價 $\ge \text{round}(\text{avg\_cost} \times 1.002, 2)$ 時為真。**沒有登記 STOP 委託的持倉不算保本鎖定**，T+3／T+4 時間停損與總經前夕清倉規則照常適用；保本卡每個持倉只送一次且不鎖定（§2.23）。
- **CC 旗標鏡像**：把投資組合的 short call 旗標鏡像到追蹤中的標的；旗標未知（`None`）不寫入；選擇權登記有無法解析的列則整批略過（不當成「沒有 CC」）。**先讀後寫**：先以 `get_cc_flags` 讀出已存旗標，只有缺少或與已存值不同時才寫入；預讀失敗則不寫入任何旗標。T+1 鏡像（上述 `T1_P1`）同屬本階段，同樣先以 `get_entry_card_keys` 讀出帳本既有鍵、只寫入缺少的列，預讀失敗則不寫入。
- **帳本依 id 讀取**：已知進場卡（含已消化者）由 `database/push_engine_state.py::get_entry_cards_by_id` 讀取；`services/push_engine_position_sync.py::read_known_entry_cards` 保留為轉呼叫它的委派。
- **多檔通道 4 持倉的出場守衛**：若同時追蹤多檔通道 4 持倉，盤中守衛（`_phase_ch4`：體制 C／MDD 強平與保本卡）、總經前夕尾盤平倉與 T+3 時間停損皆**逐檔評估每一檔**，單檔失敗不影響其餘持倉（盤中守衛下一輪再評估）；尾盤總經平倉與 T+3 時間停損節點在任一檔失敗時不標記完成、於視窗內重試。進場側的上限 `CH4_MAX_ACTIVE = 1` 不變。
- **fail-closed**：任一讀取失敗（持股嚴格讀取、委託、T+1 紀錄、帳本等）即**略過該使用者**、下一輪重試，不當成「沒有持股」。**例外**：T+1 鏡像（`mirror_t1_sends`）在帳本、已知進場卡與通道 4 中繼資料的讀取之前就已寫入，這些後續讀取失敗時鏡像仍已落地（冪等）；CC 旗標鏡像失敗只記錄、不影響其餘同步結果。**畸形 T+1 紀錄**：持倉同步以 `get_t1_p1_sends(..., skip_unknown=True)` 讀取，對不到事件標的的畸形列只被略過（不擋住該使用者的移除與停損更新），並對每個（使用者、起算日）每個程序只記一則 WARNING；讀取失敗（連線錯誤等）仍照常拋出並略過該使用者。預設（`skip_unknown=False`）仍會拋出；Tier 1 進場閘門所用的另一個 T+1 讀取（曾推過 T+1 P1 卡的標的）維持嚴格 fail-closed，不受影響。

**上線效應**：持倉同步啟用後，過去因「沒有持倉」而不會出卡的出場規則（尾盤確認、破底、第 0 段與通道 4 時間停損、通道 4 保本卡、體制 C／MDD 強平、總經前夕尾盤平倉）開始對可歸因的追蹤持倉**實際產生 P0 推播**（P0 出場變為實際 LIVE DM）。同時，體制 B 的停損合計上限（§2.12.1）以使用者已登記的 STOP 委託計算：追蹤中的第 0 段探針／RS 龍頭零股持倉若缺少涵蓋全部股數的已登記 STOP 委託，其停損風險視為未知而 fail-closed，使體制 B 新倉被擋下，因此**體制 B 要求持倉已登記停損**。

### 3.9 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描與輸入轉接層

`push_engine_ch1.py`（`Ch1DryRunPhases.phase_ch1`）於正規交易時段先透過 `filter_scanner_users(..., "push_engine")` 過濾自選使用者（若無人啟用則在抓取任何快照與期權流動性前直接早停），再依市場時窗與體制路由器旗標分派四個通道的自選池評估：

- **尾盤期 `TAIL_WINDOW_ET`（15:20–15:40 ET）— 第 0 段探針（`STAGE0`）**：當 `regime.allow_channel2` 為真（即時路由為 B）時，以 `_select_ch2_symbols` 輪轉（每檔至少間隔 `CH2_EVAL_INTERVAL` = 10 分鐘、每輪最多 `CH2_MAX_SYMBOLS_PER_TICK` = 12 檔，到期判斷容差 60 秒，`EVAL_DUE_SLACK`，與確認期一致）載入含第 0 段探針欄位的快照（`load_ch1_market_snapshot(..., include_skew=False, include_ch2_inputs=True)`），讀取 `uoa_{SYM}` 補充 STO PUT 牆觸及狀態、帶入紅線輸入（VTS、HY OAS 層級、確認過的 MDD 燈號，§2.11）、以 `STAGE0_PROBE` 層級過槽位閘門（§2.25），並計入同輪 `tick.stage0_reserved`／`tick.regime_b_stop_loss_reserved` 體制 B 雙軌預約額度（避免單輪併發超限）。`ENTRY` 建構 P1 第 0 段試單卡並經靜默防火牆派發至 `push_engine_p1_entry`（去重鍵 `push_live_ch2_p1_{user_id}_{symbol}_{date}`）。
- **確認期 `CONFIRMATION_WINDOW_ET`（11:30–15:20 ET，冬令 00:30–04:20／夏令 23:30–03:20 UTC+8，皆為隔日）— Tier 1／RS 龍頭零股／通道 4（另含 CC 賣出卡階段，§2.15；以及 STO P2 警示與翻多前哨 P2 卡；STO P2 警示每個（使用者、標的、到期日、履約價）每日於程序內最多過閘一次，且其發送失敗不跳過該標的的 Tier 1 評估，見 §2.22）**：每檔至少間隔 15 分鐘（`CH1_EVAL_INTERVAL`）、每輪最多 12 檔（`CH1_MAX_SYMBOLS_PER_TICK`）。tick 對齊每 5 分鐘邊界後 150 秒（:02:30、:07:30…，`PUSH_ENGINE_TICK_TIMES`），到期判斷容差 60 秒（`EVAL_DUE_SLACK`）；啟動補跑以實際時間判斷時段與視窗（例外：09:30:00–09:32:29 沿用格點時間，首個排程 tick 前不執行盤中階段），僅節流時戳對齊 5 分鐘格點（:02:30、:07:30…）；啟動時尚非 leader（藍綠部署）者於晉升 leader 後補跑一輪，每個程序生命週期僅一次，之後失去又取回租約時由下一個排程 tick（最多 5 分鐘）接手。評估頻率提高後，盤中瞬間成立的訊號更容易被抓到，P1／P2 推播可能增加、每日 3 筆額度可能更早用完（額度、去重鍵、閘門不變）。本輪到期標的先全部載入快照（並透過 `_persist_intraday_sto_caps` 將 `uoa_{SYM}` 中單腳 Call STO 候選寫入 `push_engine_sto_caps` 狀態機；通道讀取 `uoa_{SYM}` 僅採用 1800 秒內的快取）並對中價位標的（$150–$265）呼叫 `load_option_liquidity`，再以 `rank_ch1_candidates` 依動態評分由高到低評估（評分寫入 `diag["ch1_score"]`）：
  - **Tier 1（`regime.allow_channel1`，體制 A）**：逐使用者 fail-closed（引擎持倉讀取失敗、實際持倉未知、已持有實際部位但未通過加碼閘門（§2.27「浮盈加碼卡」）都只記 `INFO`；財報日嚴格查詢失敗則該標的本輪略過）。`ENTRY` 經 `evaluate_regime_a_capital` 檢核後建構 P1 卡，透過 `notify()` 派發至 `push_engine_p1_entry`（送達後寫入進場卡帳本，§3.8.1）（去重鍵 `push_live_ch1_p1_{user_id}_{symbol}_{stage}_{date}`）；`WATCH` 經 `build_p2_card` 派發至 `push_engine_p2_watch`（去重鍵 `push_live_ch1_p2_{user_id}_{symbol}_{watch_kind}_{date}`）。
  - **RS 龍頭零股（`regime.allow_channel3`，體制 B）**：當 `allow_channel1` 為假且 `allow_channel3` 為真時，由 `_ch3_symbol`／`_ch3_user` 以 `Ch3Inputs`（含體制 B 雙軌狀態 `_regime_b_portfolio_state` 與同輪預約額度 `tick.rs_leader_reserved`／`tick.stage0_reserved`）呼叫 `_evaluate_ch3_with_profile`；`ENTRY` 建構 P1 卡派發至 `push_engine_p1_entry`（去重鍵 `push_live_ch3_p1_{user_id}_{symbol}_{date}`），`WATCH` 建構 P2 逼近觀察卡派發至 `push_engine_p2_watch`（去重鍵 `push_live_ch3_p2_{user_id}_{symbol}_{date}`）。上述兩種派發僅在 `CH3_NEW_ENTRIES_ENABLED = True` 時發生；目前為 `False`，兩者皆只寫一列 `INFO`（§2.12）。
  - **通道 4 短線雙週期反轉共振（`_ch4_entry_eval`）**：作為當輪既未發出 Tier 1 `ENTRY`（體制 A）亦未發出 RS 龍頭零股 `ENTRY`（體制 B，`_ch3_user` 中若 RS 龍頭零股回傳 `ENTRY` 會直接 `return` 不進通道 4，RS 龍頭零股新倉停用時亦同）時之同一 tick 回退評估；凡 `regime.allow_channel4` 為真（體制 A、淺負 B、或深負 B 且 `VTS <= 1.00`）、`spot > stock_gamma_flip`、`ch4_momentum_paths` 判定路徑 B（`m65 > 0` 且 `m15 > 0`）或路徑 A（日線動能合格且 `m15 > 0`，含 $D < 0$ 的 `Golden` 色）成立、`spot >= session_vwap - eps`、且使用者目前未持有通道 4 部位（`ch4_active_ticker is None`），則先在現價 $> \$450$ 時評估路徑 C（`evaluate_channel4_path_c`，§2.23 第 6 點；`ENTRY` 即取代 A／B，P1 卡標示財報後 PEAD 零股，評估與帳本帶 `ch4_path = "C"`），否則組裝 `Ch4Inputs` 呼叫 `evaluate_channel4()` 進行路徑 B 或路徑 A 評估（`CH4_DUAL_RESONANCE`，帳本帶 `ch4_path` 為 `B`／`A`；`/x` 面板的 `_x_channel_route.py` 仍用舊的路徑 A 簽章，見 §5.4；Tier 1 的遠端 PutWall 備援失效線不傳入通道 4）；通過（`ENTRY`）者建構 P1 卡，經靜默防火牆後透過 `notify()` 派發至 `push_engine_p1_entry`（去重鍵 `push_live_ch4_p1_{user_id}_{symbol}_{date}`），送達後寫入進場卡帳本（§3.8.1）。
  - **Tier 2（第二個迴圈，體制 A／B）**：上述通道對本輪全部標的評估完後，才由 `Tier2EntryPhase` 以同一排序逐檔評估（§2.25「Tier 2 進場卡」）；`load_ch1_market_snapshot` 於快照保留完整多時間框架矩陣（`psq_matrix`）供其使用。
  - **新股輕倉事件例外（第三個迴圈，體制 A）**：既有通道與 Tier 2 迴圈完成後（`push_engine_ch1.py:1857-1865`），由 `IpoLightEventPhase`（`cogs/trading/push_engine_ipo_event.py`）以同一排序逐檔評估。先執行零 I/O 前置快篩（體制 A 允許 Tier 1、確認期內、`W` 缺失、`65m > 0` 且 `spot >= session_vwap`），通過者才查詢公司基本資料並於 `ipo_needs_room_wall` 為真時惰性載入牆位；通過後重用 `Ch1DryRunPhases._send_entry_card` 派發至 `push_engine_p1_entry`，去重鍵 `push_live_ipo_event_p1_{user_id}_{symbol}_{date}`（見 §2.32）。

**轉接層（`services/push_engine_ch1_inputs.py`）可產出**：現價、昨收（`prev_close`）、今開（`today_open`）、盤中低點（`intraday_low`）、ATR15、CallWall／PutWall、GEX profile、淨 GEX、GEX 年齡與是否過期、個股 Gamma Flip、結構失效線（現價下方距離 < 2% 的最高正 GEX 履約價 − 0.5×ATR15；無此支撐時退用距現價 > 3.0% 的負 GEX PutWall − 0.25×ATR1D 並設 `invalidation_from_put_wall`，僅供 Tier 1）、前次 CallWall（3 個交易日內最近一筆與目前不同者）、回踩舊牆與放量突破旗標（今日與前 2 個交易日的 `CLOSE_BEYOND` 突破事件，須盤中 `CANDIDATE` 或 T+1 `CONFIRMED` 且非 T+1 `FAKE`，舊牆低於目前 CallWall）、W／3D／D／65m 動能、Max Pain（`entry_max_pain_expiry`：DTE ≥ 5 第一個到期日）、財報日、`pin_noise`、目標月線、Skew 百分位、`session_vwap`（`vwap_utils.fetch_session_vwap`）與 `sto_cap_records`（`push_state.get_active_sto_caps`；讀取失敗設 `sto_cap_records_ok = False` 並跳過盤中初檢寫入以保持 fail-closed）；當 `include_ch2_inputs=True` 時另載入日線 1 年 K 棒計算 `atr_1d`（`atr_utils.compute_atr_14_from_daily_df`）、`weekly_rsi`（`rsi_reentry.compute_rsi_reentry`）、`lvn_lower_edge`（`volume_profile.calculate_volume_profile_from_df(..., days=20)`）、`sma_60`、支撐觸及旗標（`touched_support`／`support_label`）、`upper_target`（`min(flip, call_wall)`）、15m 尾盤下影線反轉 K（`tail_reversal_candle`，`_is_tail_reversal_15m`）與 `is_fundamental_blowup`（`get_active_governance_flags` 之 `CRITICAL` 旗標，讀取失敗 fail-closed 為 `True`）。缺值一律為 `None`，原因記於 `data_gaps`。通道 4 的 20 日低點不在快照內，由 `load_low_20d` 只在評估通道 4 候選時讀取。

**Skew 百分位**取自 `SentimentEngine.calculate_skew`：降級值（`is_fallback`）、缺值、非有限值、超出 0–100 或呼叫拋例外時為 `None` 並記入 `data_gaps`，不影響其他欄位。只有 Tier 1 乾跑評估以 `include_skew=True` 要求抓取；預設不呼叫 `calculate_skew`，此時百分位為 `None` 且不記 `data_gaps`。`calculate_skew` 即時計算成功時會寫入一筆 Skew 歷史樣本，因此抓取 Skew 時轉接層並非完全唯讀。

**不可產出（以缺值或 `False` 交給評估器，維持 fail-closed）**：UOA 掃單階梯、顯式 `sto_cap_price`（改由 `sto_cap_records` 供應已驗證 `CONFIRMED_HARD_CAP`）、CallWall 向上重錨定、段位均價與持股、原／新 CallWall、原牆翻支撐、合併停損。後五類只在持股通過加碼閘門時由引擎部位、進場卡帳本、快照與已登記停損組出（§2.27），持股為 0 時一律維持缺值。

**實際後果**：第一段固定缺 UOA 掃單階梯（非幾何原因）；因此在 UOA 未接線前，第一段的實際判定只會是 `BLOCKED` 或 `VETOED`，以 `INFO` 判定寫入日誌，第一段的 `ENTRY`、回踩 `WATCH` 與釘住 `WATCH` 只能由固定輸入的測試觸發。第二、三段不依賴 UOA，通過加碼閘門與評估器即可實際出卡。評估器若回傳 `ENTRY`／`WATCH`，才會組卡、過靜默防火牆並記 `WOULD_PUSH`／`SILENCED`。

**影子評估**：僅當實際判定為 `VETOED` 時，以相同輸入、只把 UOA 掃單階梯改為通過，再呼叫一次 `_shadow`（純計算、不寫資料庫）。結果寫入該筆紀錄的 `diagnostics.shadow` 後先以 `_info` 寫入日誌：不新增額外日誌列、不組卡、不過靜默防火牆、不記為會推播，實際的狀態、原因與判定完全不受影響。影子評估拋例外時 `shadow` 為 `{"assumption": "UOA_PASSED", "error": true}`，實際紀錄照寫。僅在 `_info` 日誌寫入成功（`logged` 為真）且影子結果為 `WATCH`／`PIN_NOISE` 時，才將該標的寫入 OpEx 重估清單（引數與實際釘住路徑相同，§2.20）；重估清單寫入失敗僅記 warning，不再於 `diagnostics.shadow` 加上 `reeval_write_failed`。影子結果是「假設 UOA 通過」的前向樣本，不代表實際會出卡。

**診斷 payload**（`payload.diagnostics`）：`status`、`stage`、`entry_kind`、`watch_kind`、`slow_bull_exempt`、`rr`、`data_gaps`、`retest`（`floor`、`failure_line`、`mid`、`rr`、`threshold`、`in_zone`、`live_rr`）、`skew_percentile`、`skew_percentile_source`、`sto_cap_status`、`sto_cap_strike`、`wall_basis`（`DTE5` 或 `NEAR`：`rr` 以哪一道牆計算；`DTE5` 另有 `dte5_call_wall`、`dte5_wall_status`；`shadow` 亦帶 `wall_basis`）、`pin`（`status`、`weekly_oi_share`、`weekly_gex_share`、`ex_weekly_call_wall`、`monthly_expiry`、`reasons`）、`earnings_date`；僅 CH4 評估的列另有 `ch4_path`、`momentum_path_a`。未進入評估器的列，評估相關欄位為 `null`。實際判定為 `VETOED` 的列另有 `shadow`（`assumption`、`status`、`stage`、`entry_kind`、`watch_kind`、`slow_bull_exempt`、`rr`、`reasons`、`retest`（格式同上）；非有限值為 `null`；評估失敗時只有 `assumption` 與 `error`），其他列沒有此鍵。OpEx 歸檔 payload 為 `week_key`、`symbols`、`label`、`shadow_assumption`；重估 payload 亦帶 `shadow_assumption`。

日誌量限制：`VETOED`／`BLOCKED` 每標的 × 每使用者 × 每 15 分鐘寫一筆（前哨池標的最快每個 tick 一筆）；控制面輪詢（`_log_rows`）查詢 `get_dry_run_log` 時以 `event_kinds=_CONTROL_EVENT_KINDS` 過濾（僅掃描 `REGIME`、`EXIT`、`STATE`、`EXIT_DATA_INVALID`、`OVERDUE_ACTION`、`OPEX_REEVAL_ARCHIVE`、`CH4_MACRO_KEEP`、`CH4_TRAILING_STOP`、`TIER2_EMA8_WATCH`），`CH1_ENTRY`／`OPEX_REEVAL` 列已被排除在外，不會填滿 `LOG_SCAN_LIMIT`（5000）而誤觸不完整讀取失敗。影子評估不增加列數。

## 4. 關鍵具名常數與物理約束

| 常數 | 值 | 說明 | 位置 |
| :--- | :--- | :--- | :--- |
| `REGIME_C_MAX_BUFFER_PCT` | −1.0 | Regime C 緩衝上限（嚴格低於）；取自 `-GAMMA_FLIP_DEEP_BREACH_PCT` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_C_MIN_VIX` | 22.0 | Regime C 最低 VIX（含）；取自 `DEEP_BREAKDOWN_MIN_VIX` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_C_MIN_VTS_EXCLUSIVE` | 1.0 | Regime C VTS 下限（嚴格大於）；取自 `DEEP_BREAKDOWN_MIN_VTS` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_A_MIN_BUFFER_PCT` | 0.0 | Regime A 最低緩衝（含） | `nexus_core/market_analysis/push_engine/router.py` |
| `UNLOCK_FULL_CC_MIN_BUFFER_PCT` | 1.5 | `unlock_full_cc` 緩衝門檻（嚴格大於） | `nexus_core/market_analysis/push_engine/router.py` |
| `CH4_MDD_CLOSE_THRESHOLD`／`CH4_MDD_RED_THRESHOLD` | −0.065／−0.090 | 通道 4 30 日 MDD 的基準值（黃燈 −6.5% 引用 `MDD_YELLOW_DD`／紅燈 −9.0% 引用 `MDD_RED_DD`）；兩者都沒有正式環境讀取端，僅保留為測試釘住的基準值，執行期讀 `guard_profile.mdd_yellow_dd` | `nexus_core/market_analysis/push_engine/router.py` |
| `TIER1_PSQ_MIN_PCT`／`TIER1_PSQ_MAX_PCT` | 10.0／30.0 | Regime B 的 −1x 建議比例區間（沿用既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `MACRO_TIER1_PRE_HOURS`／`MACRO_TIER1_EXTENDED_PRE_HOURS` | 8.0／48.0 | Tier-1 總經黑窗事前核心小時數（8h）／通道 4 縮窗豁免檢核起始小時數（48h） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CH4_EXEMPT_MIN_EARNINGS_HOURS`／`CH4_EXEMPT_MIN_RVOL_15M` | 72.0／1.2 | 通道 4 總經 Tier-1 縮窗豁免條件：距財報 > 72h、15m RVOL ≥ 1.2 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CH4_EXEMPT_MIN_ADV_DOLLAR`／`CH4_EXEMPT_MIN_ROLLING_30D_MDD` | 500,000,000.0／−0.025 | 通道 4 總經 Tier-1 縮窗豁免條件：日均成交金額 > 5 億美元、30 日 MDD > −2.5% | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CH4_MACRO_NEXT_OPEN_WINDOW_HOURS` | 8.0 | 通道 4 總經前夕尾盤平倉：下一交易日開盤後納入檢核的視窗（小時） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER2_PRE_HOURS` | 4.0 | Tier-2 總經黑窗事前小時數 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_POST_MINUTES` | 30.0 | 總經黑窗事後分鐘數 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER1_TERMS` | 利率決策、FED DECISION、INTEREST RATE DECISION、CPI、非農就業、NONFARM、NON FARM | Tier-1 關鍵字（不分大小寫；刻意不用單獨的「FOMC」與「非農」，以免誤中會議紀要、經濟預測與小非農） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER2_TERMS` | PCE、ISM、JOLT | Tier-2 關鍵字 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `DAILY_CIRCUIT_BREAKER_MAX_TRADES` | 3 | 每日筆數達此值即熔斷（只計實際送出的 P1 進場卡，含 T+1；出場與排程執行不計入） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CH4_RESERVED_DAILY_SLOTS` | 1 | 第 3 筆額度保留給通道 4 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CASH_SCENARIO_NON_CH4_CAP` | A = 1、B = 2 | 非通道 4 的 P1 新倉／加碼單日上限（情境未知按 A） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `PREFLIP_MAX_SYMBOLS_PER_TICK` | 3 | 翻多前哨池每輪最多占用的 Tier 1 掃描名額（總上限 12） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `PREFLIP_POOL_TTL` | 60 分鐘 | PRE_CALIBRATION：翻多前哨池項目自最近一次命中起，60 分鐘未再次命中即過期 | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `SIGNAL_COOLDOWN_MINUTES` | 60.0 | 冷卻時間（分鐘） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `WHITELIST_KINDS` | PRE_EXECUTION_REMINDER、SCHEDULED_EXECUTION、BOXX_SWEEP、EXIT、CC_CLOSE | 靜默白名單訊息種類 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MDD_RED_LOCKOUT_BLOCKED_KINDS` | NEW_POSITION、ADD_POSITION、MINUS3X_BUY、CC_SELL、HEDGE_SWITCH | MDD 紅燈鎖定時封鎖之訊息種類（連 P0 亦阻擋） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `_PRIORITY_ORDER` | P2 = 1、P1 = 2、P0 = 3 | 冷卻階級的優先級權重（階級 = 權重 × 10 + stage） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `OPEN_SPREAD_WINDOW_ET` | 09:30–10:00 | 開盤價差期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `FIRST_ROUND_EXECUTION_WINDOW_ET` | 10:00–10:15 | 首輪例行限價執行期（僅放行白名單排程執行，禁止新倉） | `nexus_core/market_analysis/push_engine/clock.py` |
| `MOMENTUM_GAP_WINDOW_ET` | 10:15–11:30 | 動能缺口期（程式碼標籤為「動能缺口期」，防火牆原因文字為「動能斷層期」） | `nexus_core/market_analysis/push_engine/clock.py` |
| `CONFIRMATION_WINDOW_ET` | 11:30–15:20 | 確認期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `TAIL_WINDOW_ET` | 15:20–15:40 | 尾盤期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `SESSION_OPEN_ET` | 09:30 | 開盤時間 | `nexus_core/market_analysis/push_engine/clock.py` |
| `REGULAR_CLOSE_ET` | 16:00 | 常規收盤；早於此即為半日市 | `nexus_core/market_analysis/push_engine/clock.py` |
| `TAIL_CORE_ET` | 15:30 | 常規日尾盤核心 | `nexus_core/market_analysis/push_engine/clock.py` |
| `PRE_EXECUTION_REMINDER_ET` | 09:55 | 執行前提醒 | `nexus_core/market_analysis/push_engine/clock.py` |
| `EXECUTION_ET` | 10:00（冬令 23:00／夏令 22:00 UTC+8） | 執行時間 | `nexus_core/market_analysis/push_engine/clock.py` |
| `POST_CLOSE_SCAN_ET` | 16:15 | 常規日盤後掃描 | `nexus_core/market_analysis/push_engine/clock.py` |
| `_TAIL_CORE_OFFSET`／`_POST_CLOSE_OFFSET` | 30 分／15 分 | 尾盤核心＝收盤前 30 分；盤後掃描＝收盤後 15 分 | `nexus_core/market_analysis/push_engine/clock.py` |
| `_LOOKBACK_DAYS` | 10 | `session_anchor_date` 最多回溯天數 | `nexus_core/market_analysis/push_engine/clock.py` |
| `EARNINGS_LOCK_DAYS` | 2 | 財報隔離天數（ET 日曆日 0～2 ≈ 48 小時）；等於既有 `EARNINGS_ISOLATION_DAYS`；Tier 1／第 0 段探針／RS 龍頭零股適用 | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_EARNINGS_LOCK_DAYS` | 3 | **僅通道 4** 的財報隔離天數（ET 日曆日 0～3 ≈ 72 小時） | `nexus_core/market_analysis/push_engine/common.py` |
| `GEX_MAX_AGE_MINUTES` | 30.0 | GEX 資料年齡上限（分鐘） | `nexus_core/market_analysis/push_engine/common.py` |
| `MAX_PAIN_MAX_PREMIUM_PCT` | CH1 15.0、STAGE0 15.0、RS_LEADER 25.0 | Max Pain 上限（%）；CH1／STAGE0 為現價分母、RS_LEADER 為 Max Pain 分母 | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_MAX_ACTIVE`／`CH4_MAX_PAIN_MAX_DEVIATION_PCT` | `1`／`18.0` | 通道 4 同時最多持有檔數／現價分母 Max Pain 偏離上限（%） | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_MAX_PAIN_NEAR_LOW_DEVIATION_PCT`／`CH4_MAX_PAIN_NEAR_LOW_MULT`／`CH4_LOW_LOOKBACK_SESSIONS` | `22.0`／`1.12`／`20` | 通道 4 路徑 A／B：現價 ≤ 20 日低點 × 1.12 時的放寬上限（%）、倍數與回看交易日數 | 同上 |
| `CH4_ACTION_BREAKEVEN_LOCK`／`CH4_ACTION_TIME_STOP`／`CH4_ACTION_LIQUIDATE`／`CH4_ACTION_MACRO_FLATTEN` | `CH4_BREAKEVEN_LOCK`／`CH4_TIME_STOP`／`LIQUIDATE_CH4`／`CH4_MACRO_FLATTEN` | 通道 4 P0 出場動作代碼 | `nexus_core/market_analysis/push_engine/common.py` |
| `STO_WEEKLY_PIN_MAX_DTE`／`STO_INTRAWEEK_MIN_DTE`／`STO_INTRAWEEK_MAX_DTE`／`STO_MIDTERM_MIN_DTE` | `2`／`3`／`4`／`5` | STO Call DTE 三分桶界線：`WEEKLY_PIN_NOISE`（0–2）、`INTRAWEEK_PRESSURE`（3–4）、`MIDTERM_TWO_STAGE`（≥ 5） | `nexus_core/market_analysis/push_engine/sto_cap.py` |
| `STO_CAP_MIN_OI_DELTA`／`STO_CAP_MIN_OI_RATIO` | `500`／`0.25` | 階段 2b 升級為 `CONFIRMED_HARD_CAP` 之次日 OI 增量門檻：`max(500, 0.25 × sto_volume)` | `nexus_core/market_analysis/push_engine/sto_cap.py` |
| `MAX_PAIN_PREMIUM_EPS` | 1e-9 | 乖離比較容差，避免剛好等於上限被誤否決 | `nexus_core/market_analysis/push_engine/common.py` |
| `CH1_FULL_SHARES` | 100 | Tier 1 整手單位（Q19）；僅為三段之和的記錄，評估邏輯不直接引用 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE_SHARES` | {1: 30, 2: 40, 3: 30} | Tier 1 三段目標股數 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_MIN_RR` | 1.50 | 第一段 R/R 門檻（Q2，計畫預設值；含 ε 容差，≥） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STRICT_MIN_RR` | 2.20 | 第一段嚴格模式 R/R 門檻；非嚴格模式只在備註記錄是否達標 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE2_MIN_RR` | 2.20 | 第二段 R/R 門檻（≥） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_ATR15_MULT` | 2.5 | 風險 = max(2.5×ATR15, 2.0% 現價, 現價 − 結構失效線) | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_MIN_PCT` | 2.0 | 風險下限（% 現價） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_MAX_PCT` | 8.0 | 風險上限（% 現價；超過否決，含 ε 容差） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_WALL_MIN_ROOM_PCT` | 1.5 | 牆距鎖：到牆或 STO 上限的空間下限（%；低於否決） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_SKEW_PCTL_MAX` | 90.0 | 偽突破鎖：Skew 百分位嚴格大於此值否決 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_ADD_MIN_GAIN_RATIO` | 1.01 | 1→2 鎖：現價 ≥ 第一段均價 × 1.01 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_ADD_ATR15_MULT` | 0.5 | 1→2 鎖：或現價 ≥ 第一段均價 + 0.5×ATR15 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE3_WALL_BUFFER_PCT` | 0.5 | 第三段（Q18）：現價須低於新 CallWall × (1 − 0.5%) | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `_EPS`（Tier 1） | 1e-9 | Tier 1 比較容差 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `SLOW_BULL_EXEMPT_ROOM_PCT` | 1.0 | 慢牛豁免牆距門檻（%） | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `SLOW_BULL_EXEMPT_MIN_RR` | 0.60 | 慢牛豁免 R/R 門檻 | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `RETEST_STAGE1_MIN_RR／RETEST_STAGE2_MIN_RR` | 1.20／2.20 | 回踩 R/R 門檻（第一段／第二段） | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `RETEST_MAX_DEPTH_PCT` | 8.0 | 回踩區上緣距現價上限（%） | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `WEEKLY_PIN_NOISE_THRESHOLD` | 0.50 | 即期占比達此值判 NOISE | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `WEEKLY_PIN_MAX_DTE` | 2 | 即期週選 DTE 上限 | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `PIN_NOISE_MAX_AGE_MINUTES` | 60.0 | pin 資料年齡上限（分鐘） | `nexus_core/market_analysis/push_engine/ch1_mechanisms.py` |
| `CH1_EVAL_INTERVAL／CH1_MAX_SYMBOLS_PER_TICK` | 15 分／12 | Tier 1／RS 龍頭零股／通道 4 確認期自選掃描節流（15 分／每輪最多 12 檔） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `SKEW_REFRESH_INTERVAL` | 30 分 | Skew 即時計算節流（會寫 `sentiment_history`，與評估間隔脫鉤） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `EVAL_DUE_SLACK` | 60 秒 | 自選掃描與 Skew 到期判斷的 tick 抖動容差 | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `PUSH_ENGINE_TICK_TIMES` | 每 5 分鐘邊界後 150 秒 | tick 排程時刻（:02:30、:07:30…，ET） | `nexus_core/cogs/trading/push_engine_dry_run.py` |
| `CH2_EVAL_INTERVAL／CH2_MAX_SYMBOLS_PER_TICK` | 10 分／12 | 第 0 段探針尾盤期（15:20–15:40 ET）自選掃描節流（10 分／每輪最多 12 檔） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `_SUPPORT_TOUCH_MAX_DIST_PCT` | `1.5` | 第 0 段探針支撐觸及判斷距離容差（%） | `nexus_core/cogs/trading/push_engine_ch1.py`、`nexus_core/services/push_engine_ch1_inputs.py` |
| `OPEX_REEVAL_MAX_PER_TICK／OPEX_EXPIRE_DAYS` | 6／14 | 重估每輪上限與過期天數 | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `SHADOW_ASSUMPTION` | 「UOA_PASSED」 | 影子評估的假設名稱；寫入 `diagnostics.shadow.assumption` 與歸檔／重估的 `shadow_assumption` | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `STAGE0_MAX_TICKERS` | 1 | 第 0 段最多同時持有標的數；已達即 BLOCKED | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_TOTAL_PCT` | 2.5 | 第 0 段合計資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_SINGLE_PCT` | 2.5 | 第 0 段單筆資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_TARGET_SHARES_MIN／STAGE0_TARGET_SHARES_MAX` | 10／15 | 目標股數區間；上限 15 為硬上限，下限 10 僅為備註門檻 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_PIN_ATR1D_MULT` | 1.2 | 殺幅門檻：max(前收, 今開) − 盤中低點 ≥ 1.2×ATR1D（原 1.5；仍須觸及支撐） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_MAX_PCT` | 8.0 | 第 0 段探針否決用停損的寬度上限（%）；嚴格大於即否決，剛好 8.0% 放行 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_LVN_MAX_BELOW_LOW_PCT` | 1.5 | PRE_CALIBRATION：LVN 低於盤中低點超過此幅度即不採用於停損；此規則可能提高否決用停損與 R/R（放寬方向） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_BUFFER_PCT` | 2.0 | 否決用停損緩衝（Q16）：低點 × (1 − 2.0%)；只用於寬度與 R/R 否決 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_BUFFER_MIN_PCT` | 1.5 | 僅記錄規格範圍下界，計算不使用 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_LOSS_PCT_NAV` | 0.2 | 單筆停損虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MIN_REBOUND_RR` | 1.5 | 反彈 R/R 門檻（Q16；含容差，≥；以否決用停損計算） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_CAP_PCT` | 3.5 | 實際停損距現價的最大寬度（%）：停損 = max(低點, 現價 × (1 − 3.5%)) | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_VTS_RATIO` | 1.0 | VTS 紅線；嚴格大於或未知即封鎖 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `CASH_SCENARIO_B_MIN_FREE_PCT` | 6.0 | 現金情境 B 所需可用現金（% NAV） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `TIER2_EXEMPT_PRE_HOURS` | 4.0 | Tier 2 PCE／CPI 豁免起點（事件前小時；止於事件後 30 分） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `TIER2_BREAKOUT_SINGLE_PCT`／`TIER2_PULLBACK_SINGLE_PCT` | 0.015／0.030 | Tier 2 單檔名目上限（佔 NAV 小數） | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `TIER2_TOTAL_MAX_PCT` | 0.050 | Tier 2 合計名目上限 | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `TIER2_SINGLE_RISK_PCT`／`TIER2_TOTAL_RISK_PCT` | 0.0025／0.0045 | Tier 2 單筆／合計風險上限 | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `TIER2_STOP_ATR_MULTIPLE`／`TIER2_STOP_FLOOR_RATIO` | 1.5／0.915 | Tier 2 停損 ATR 倍數與下限比例 | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `TIER2_MIN_STOP_WIDTH_PCT` | 2.0 | Tier 2 停損最小寬度（%） | `nexus_core/cogs/trading/push_engine_tier2.py` |
| `TIER2_MIN_HTF_POSITIVE` | 2 | W／3D／D 正向週期下限 | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `EMA_SPAN`／`EMA_WARMUP_MULT` | 21／3 | Tier 2 進場 EMA 與最少日線根數倍數 | `nexus_core/market_analysis/push_engine/tier2_signal.py` |
| `MAX_D_CLOSE_DEVIATION` | 0.001 | D 擠壓收盤與日線收盤最大相對差 | `nexus_core/market_analysis/push_engine/tier2_signal.py` |
| `_UPGRADE_EMA_SPAN` | 8 | 升級前收盤須不低於的日線 EMA | `nexus_core/cogs/trading/push_engine_tier2.py` |
| `TIER2_EMA21_EXIT_ACTION`／`TIER2_EMA8_WATCH_ACTION`／`TIER2_EMA8_ACT_ACTION` | `TIER2_EMA21_EXIT`／`TIER2_EMA8_WATCH`／`TIER2_EMA8_ACT` | Tier 2 EMA 出場動作代碼 | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `TIER1_EMA21_EXIT_ACTION`／`TIER1_EMA8_WATCH_ACTION`／`TIER1_EMA8_ACT_ACTION` | `TIER1_EMA21_EXIT`／`TIER1_EMA8_WATCH`／`TIER1_EMA8_ACT` | Tier 1 EMA 出場動作代碼 | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `RULE_TIER1_EMA_EXIT` | `TIER1_EMA_EXIT` | Tier 1 EMA 出場啟用日的規則鍵 | `nexus_core/database/push_engine_state.py` |
| `_TIER1_EMA_CHANNELS` | `CH1`／`RS_LEADER`／`CH4` | Tier 1 EMA 出場適用通道 | `nexus_core/cogs/trading/push_engine_dry_run.py` |\n| `push_engine_positions.ema21_reminder_streak_start`／`ema21_exempt_through` | ISO 日期或 NULL | 已送達提醒的跌破段起始日／豁免段最後確認仍在 21 EMA 下方的交易日 | `nexus_core/database/push_engine_state.py` |
| `_CMP_EPS`／`_LOSS_EPS`（第 0 段探針） | 1e-9 | 第 0 段探針門檻比較與虧損上限容差 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `CH3_NEW_ENTRIES_ENABLED` | `False` | RS 龍頭零股是否開新倉（§2.12） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `RS_MAX_ACTIVE` | 1 | RS 龍頭零股最多同時持有檔數 | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_MAX_CAPITAL_PCT` | 10.0 | RS 龍頭零股單檔資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_ATR15_MULT` | 2.0 | 風險 = max(2.0×ATR15, 2.0% 現價) | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_MIN_PCT` | 2.0 | 風險下限（% 現價） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_MAX_PCT` | 10.0 | 停損寬度上限（% 現價；超過否決，含 ε 容差） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_MAX_LOSS_PCT_NAV` | 1.0 | 單筆停損虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_P2_APPROACH_PCT` | 2.0 | 逼近觀察（Q17）：現價低於原 CallWall 0 ～ 2.0%（含 ε）給 P2 WATCH | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_MIN_STO_CAP_ROOM_PCT` | 2.0 | RS 龍頭零股確認 STO 硬封頂上方最小空間要求（%） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `_EPS`（RS 龍頭零股） | 1e-9 | RS 龍頭零股比較容差 | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `CH4_MIN_ROOM_PCT` | 2.0 | 通道 4 鎖 3：相對 `min(DTE≥5 CallWall, CONFIRMED_HARD_CAP)` 最小空間（%） | `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `CH4_DUAL_RESONANCE_MIN_RR` | `1.0` | 通道 4 路徑 A／B 至第一道目標牆之最低 R/R（`1.00x`） | `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `CH4_STOP_ATR15_MULT`／`CH4_STOP_MIN_PCT` | `1.5`／`2.5` | 通道 4 停損計算 `max(1.5×ATR15, 2.5%×S, S−失效線)` | `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `CH4_STOP_MAX_PCT` | `8.5` | 通道 4 放棄寬度上限（8.5%） | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_GAP_SHOCK_PCT` | `15.0` | 通道 4 跳空壓力損失比例（%）；`gap_shock_loss_pct_of_nav(notional, nav)` 回傳佔 NAV 百分比 | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD`／`CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV` | `-0.02`／`0.5` | 總經前夕低風險保留例外：30 日 MDD（小數）須嚴格大於 −0.02，−15% 跳空損失須嚴格小於 0.5% NAV | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CH4_ACTION_MACRO_KEEP` | `CH4_MACRO_KEEP` | 總經前夕保留通知的動作名稱（`should_act = False`） | `nexus_core/market_analysis/push_engine/common.py` |
| `CH4_BRIDGE_BTO_MIN_DTE`／`CH4_HIGH_PRICE_BRIDGE_BONUS` | `14`／`25.0` | 高價龍頭跨通道銜接月選 BTO Call 最低 DTE（14）與動態排序加權分數（+25 分） | `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `WEEKLY_RSI_OVERSOLD` | 30.0 | 第 0 段探針鎖 1：週線 RSI ≤ 30 視為超賣（沿用既有常數） | `nexus_core/market_analysis/rsi_reentry.py` |
| `MODE_DRY_RUN`／`MODE_LIVE` | `DRY_RUN`／`LIVE` | 狀態表命名空間（`push_engine_dry_run.py` 狀態寫入使用 `DRY_RUN`；CC 平倉排程 `CcCloseSchedulerCog`、−3x 清倉排程 `Minus3xLiveSchedulerCog` 與 T+1 停損旗標寫入使用 `LIVE`；停損旗標由 `has_long_stopout_any_mode` 跨命名空間讀取） | `nexus_core/database/push_engine_state.py` |
| `CHANNEL_CH1`／`CHANNEL_STAGE0`／`CHANNEL_RS_LEADER`／`CHANNEL_CH4` | `CH1`／`STAGE0`／`RS_LEADER`／`CH4` | 持倉通道代碼 | `nexus_core/database/push_engine_state.py` |
| `ACTION_MINUS3X_LIQUIDATE`／`ACTION_BREAKDOWN_EXECUTE`／`ACTION_CC_CLOSE`／`ACTION_CH4_TIME_STOP`／`ACTION_LONG_CALL_CLOSE` | 同名字串（`LONG_CALL_CLOSE`） | 排程動作種類 | `nexus_core/database/push_engine_state.py` |
| `ACTION_STATUS_*` | PENDING、REMINDED、EXECUTED、CANCELLED | 排程動作狀態 | `nexus_core/database/push_engine_state.py` |
| `_EPS`（router） | 1e-9 | 路由器邊界比較容差 | `nexus_core/market_analysis/push_engine/router.py` |
| `MINUS3X_UNDERLYING` | SQQQ → QQQ、SPXU → SPY、SOXS → SOXX | −3x ETF 的底層標的（Q11），條件⑤的日線 SQZ 動能取自底層 | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `MINUS3X_EXIT_MIN_BUFFER_PCT` | −1.0 | 緩衝回到此值（含）以上即無條件清倉（§2.13 條件④） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_CLOSE_PROFIT_PCT` | 50.0 | CC 平倉獲利門檻（%，Q12；含容差，≥） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_CLOSE_MAX_DTE` | 14 | CC 平倉 DTE 上限（日，≤；DTE 為負視為無效） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_CLOSE_EARNINGS_HOURS` | 48.0 | CC 平倉距財報小時數上限（≤；已過去的財報不觸發） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_PIN_RISK_MAX_DTE` | 2 | Pin Risk：執行日 DTE 上限（含） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_PIN_RISK_SPOT_BAND_PCT` | 1.0 | Pin Risk：現價距履約價帶寬（%，含） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `CC_PIN_RISK_RESIDUAL_PCT` | 20.0 | Pin Risk：殘值 mid／entry 下限（%，嚴格大於） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `ENTRY_WALL_CACHE_TTL_SECONDS` | 240 | 進場／CC 用 DTE ≥ 5 CallWall 的快取秒數（§2.9.1） | `nexus_core/services/dte5_wall_service.py` |
| `ENTRY_WALL_LOAD_TIMEOUT_SECONDS` | 20 | 單一標的 DTE ≥ 5 CallWall 載入時限（秒） | `nexus_core/services/dte5_wall_service.py` |
| `CC_SELL_WALL_PROXIMITY_PCT` | 1.5 | CC 賣出：現價須落在 CallWall 下方此百分比內（Q26；含 0、含容差） | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `_EPS`（exits_hedge_cc） | 1e-9 | 第四層 −3x、CC 比較容差 | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `MINUS3X_ETF_SYMBOLS` | SQQQ、SPXU、SOXS | −3x 清倉規則適用的標的（沿用既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `MINUS3X_MAX_SWING_TRADING_DAYS` | 10 | −3x 持有交易日上限（≥ 即清倉，§2.13 條件③；既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `CORE_HEDGE_MIN_SHARES` | 100 | 核心持倉與 CC 賣出的股數門檻（含；既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `NET_DELTA_FLOOR_PCT` | −120.0 | 等效淨 Delta 守門下限（%；既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `STAGE0_MAX_HOLD_TRADING_DAYS` | 5 | 第 0 段時間停損：持有 ≥ 5 交易日無條件獲利了結轉泊（Q14） | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `STAGE0_TAKE_PROFIT_MIN_DAYS` | 3 | 第 0 段提前獲利了結的最少持有交易日（Q14） | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `BREAKDOWN_RECENT_ENTRY_TRADING_DAYS` | 5 | 盤後破底只適用於開倉 ≤ 5 交易日（含）的部位（Q15） | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `BREAKDOWN_SWING_LOOKBACK_SESSIONS` | 10 | 波段低點回看 session 數；僅供呼叫端計算 `swing_low`，判定不直接引用 | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `PRICE_EPS` | 1e-9 | 持倉出場價格比較容差（嚴格低於須扣除容差） | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `CH4_BREAKEVEN_TRIGGER_GAIN_PCT`／`CH4_BREAKEVEN_LOCK_MULT` | `2.5`／`1.002` | 通道 4 保本鎖定浮盈觸發門檻（預設 +2.5%；路徑未知亦用此值）與 STOP MARKET 上移倍率（+0.2%） | `nexus_core/market_analysis/push_engine/exits_positions.py`、`nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `CH4_PATH_A_CONSERVATIVE_BREAKEVEN_PCT`／`CH4_PATH_C_BREAKEVEN_PCT` | `3.0`／`2.5` | 通道 4 保本鎖依路徑：基準組路徑 A 為 +3.0%；路徑 C 為 +2.5%；路徑 B、擴張組與路徑未知取 `ch4_breakeven_trigger_gain_pct`（2.5）；`ch4_breakeven_trigger_pct(path, profile)` | `nexus_core/market_analysis/push_engine/common.py` |
| `BREAKEVEN_MIN_UNREALIZED_R`／`BREAKEVEN_MIN_ATR_MULTIPLE` | `1.0`／`1.0` | 保本停損上移的必要條件：浮盈 +1R（相對進場卡初始停損）或 1.0×ATR(1D)，任一達標 | `nexus_core/market_analysis/breakeven_gate.py` |
| `CH4_ATR_TIMEOUT_SECONDS` | `10.0` | 通道 4 保本判定抓取日線 ATR 的逾時秒數；逾時視為 ATR 缺值 | `nexus_core/cogs/trading/push_engine_dry_run.py` |
| `CH4_PATH_C_MIN_PRICE`／`CH4_PATH_C_MAX_DAYS_SINCE_T0` | `450.0`／`3` | 路徑 C：現價須高於 \$450；距財報 T0 的交易日數上限（T+3） | `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py` |
| `CH4_PATH_C_GAP_MIN_PCT`／`CH4_PATH_C_GAP_MAX_PCT` | `3.0`／`12.0` | 路徑 C：T0 跳空幅度區間（%） | 同上 |
| `CH4_PATH_C_MIN_IV_CRUSH_PCT`／`CH4_PATH_C_MAX_IVR` | `20.0`／`60.0` | 路徑 C：IV crush $\ge$ 20% 或 IVR $<$ 60 擇一（`ivr` 目前恆缺值） | 同上 |
| `CH4_PATH_C_MIN_UOA_DTE`／`CH4_PATH_C_MIN_RVOL_15M` | `14`／`1.3` | 路徑 C：新 UOA 最短 DTE 下限；15 分鐘 RVOL 下限 | 同上 |
| `CH4_PATH_C_MIN_ROOM_PCT`／`CH4_PATH_C_MIN_RR`／`CH4_PATH_C_MAX_PAIN_EARLY_PCT` | `2.5`／`1.0`／`20.0` | 路徑 C：天花板空間下限（%）、第一道目標牆 R/R 下限、T0 後 $\le$ T+1 的 Max Pain 偏離上限（%） | 同上 |
| `CH4_PATH_C_VWAP_ATR_MULT`／`CH4_PATH_C_MIN_MINUTES_AFTER_OPEN` | `0.5`／`75` | 路徑 C 較緊停損 VWAP − 0.5×ATR15；開盤後最少分鐘數（衍生最早時刻 10:45 ET，不是新時間窗） | 同上 |
| `CH4_MAX_HOLD_TRADING_DAYS` | `3` | 通道 4 T+3 時間停損最長持有交易日 | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `_NO_ACT_PRIORITY` | `"NONE"` | 不動作決定的優先級字串（不是 P0／P1／P2） | `nexus_core/market_analysis/push_engine/exits_positions.py` |
| `STOP_PLACEMENT_SECONDS` | 30 | P1 卡：成交後掛硬停損的時限（秒） | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `CH4_MAX_STOP_WIDTH_PCT` | `8.5` | 通道 4 P1 卡停損寬度上限顯示常數（%；別名，等於 `CH4_STOP_MAX_PCT`） | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `P1_ITEM_COUNT` | 6 | P1 卡固定項目數（進場卡與 CC 卡皆 6 項，數量不符拋 `ValueError`） | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `CC_CANCEL_STOP_LINE` | 「先撤該批百股 STOP MARKET」 | CC 賣出卡的紅字與第三項文字 | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `ADD_ON_STOP_NOTE` | 「先撤舊單再合併掛單一張最新總股數 STOP MARKET」 | P1 進場卡加碼時附加於第六項 | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `MISSING_TEXT` | 「缺值」 | 缺值或非有限數值的顯示文字，取代 nan／inf | `nexus_core/market_analysis/push_engine/card_payload.py` |
| `MAX_REGIME_A_SLOTS`／`YELLOW_REGIME_A_SLOTS` | `2`／`1` | 體制 A Tier 1 並行槽位上限（正常／黃燈降檔） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `NORMAL_STAGE1_SHARES`／`YELLOW_STAGE1_SHARES` | `30`／`15` | 體制 A Tier 1 第 1 段原通道股數上限（正常／黃燈降檔；出卡股數見 §2.27） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `AGGRESSIVE_*`／`CONSERVATIVE_*`／`THROTTLED_SINGLE_NAME_CAP_PCT` | 見 §2.27 | 個股進場首批、單筆風險與單一個股上限 | `nexus_core/market_analysis/push_engine/entry_sizing.py` |
| `HALVE_SPX_BUFFER_PCT` | `0.50` | SPX 緩衝低於此值（%）時半額 | `nexus_core/market_analysis/push_engine/entry_sizing.py` |
| `DAILY_STOP_ATR_MULTIPLE`／`DAILY_STOP_FLOOR_RATIO`／`ATR_PLACEHOLDER_MAX` | `1.5`／`0.915`／`0.01` | 日線停損的 ATR 倍數、價格下限比例、ATR 佔位值門檻 | `nexus_core/market_analysis/push_engine/entry_sizing.py` |
| `SIZING_MIN_STOP_WIDTH_PCT`／`SIZING_CH4_MIN_STOP_WIDTH_PCT` | `2.0`／`2.5` | 日線停損最小寬度（%） | `nexus_core/cogs/trading/push_engine_ch1.py` |
| `STRUCTURAL_LOW_SESSIONS`／`MAX_BAR_AGE_DAYS` | `10`／`7` | 結構低點回看交易日數、日線資料最大日曆天齡 | `nexus_core/services/entry_sizing_service.py` |
| `REGIME_B_MAX_TOTAL_PCT`／`REGIME_B_MAX_STOP_LOSS_PCT_NAV` | `22.0`／`1.4` | 體制 B 雙軌合計上限（% NAV）與停損虧損合計上限（% NAV） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `REGIME_A_MAX_EQUITY_PCT` | `60.0` | 體制 A 跨通道衛星權益上限（% NAV，不含 BOXX 與 SPY／QQQ） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `REGIME_B_WITH_CH4_MAX_TOTAL_PCT` | `25.0` | 體制 B 含通道 4 跨通道衛星權益上限（% NAV） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `BOXX_MIN_NAV_PCT`／`REGIME_B_BOXX_MIN_NAV_PCT`／`REGIME_B_WITH_CH4_BOXX_MIN_PCT` | `40.0`／`78.0`／`75.0` | 仍有定義但沒有執行期讀取端；BOXX 下限改由配置目標決定（§2.26） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `CH4_MAX_NOMINAL_PCT`／`CH4_MAX_LOSS_PCT_NAV` | `6.0`／`0.30` | 通道 4 單筆名目資金上限（% NAV）與單筆最大虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `CH4_DEEP_B_MAX_NOMINAL_PCT`／`CH4_DEEP_B_MAX_LOSS_PCT_NAV` | `4.0`／`0.20` | 體制 B 深負（`DEEP` 且 `VTS <= 1.00`）通道 4 減半零股名目上限（% NAV）與單筆最大虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `HIGH_PRICE_LEADER_USD` | `450.0` | 高價龍頭股現價判定門檻（> \$450） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `MID_PRICE_MIN`／`MID_PRICE_MAX` | `150.0`／`265.0` | 中價位效率標的現價區間（美元，含 `CAPITAL_EPS = 1e-9`） | `nexus_core/market_analysis/push_engine/capital_guard.py` |
| `MOMENTUM_POINTS_PER_FIELD`／`ROOM_POINTS_PER_PCT`／`ROOM_PCT_CAP`／`NET_GEX_POSITIVE_POINTS`／`MID_PRICE_BONUS` | `10.0`／`3.0`／`10.0`／`10.0`／`20.0` | Tier 1 動態評分權重：四週期動能、空間%、空間封頂、淨 GEX>0、中價位＋高期權流動性加分 | `nexus_core/market_analysis/push_engine/ch1_scoring.py` |
| `OPTION_LIQUIDITY_MAX_SPREAD_RATIO`／`OPTION_LIQUIDITY_DTE_MIN`／`OPTION_LIQUIDITY_DTE_MAX` | `0.10`／`22`／`45` | ATM Call 價差／中價上限（10%）與篩選 DTE 區間 | `nexus_core/market_analysis/push_engine/ch1_scoring.py` |
| `OPTION_LIQUIDITY_TIMEOUT_SECONDS` | `10.0` | 中價位期權流動性查詢逾時上限（秒） | `nexus_core/services/option_liquidity.py` |
| `CC_OPEN_DTE_MIN`／`CC_OPEN_DTE_MAX` | `25`／`35` | CC 開倉合約篩選 DTE 區間（含） | `nexus_core/market_analysis/push_engine/cc_contract_screen.py` |
| `CC_OPEN_DELTA_MIN`／`CC_OPEN_DELTA_MAX` | `0.20`／`0.25` | CC 開倉合約篩選 Delta 區間（含） | `nexus_core/market_analysis/push_engine/cc_contract_screen.py` |
| `CC_OPEN_IV_MIN_PCT`／`CC_OPEN_IV_MAX_PCT` | `45.0`／`85.0` | CC 開倉合約篩選 IV 區間（%，含）；`CC_OPEN_IV_MIN_PCT` 同時為 VIX ≥ 門檻或缺值時的下限 | `nexus_core/market_analysis/push_engine/cc_contract_screen.py` |
| `CC_OPEN_IV_MIN_PCT_LOW_VIX`／`CC_OPEN_IV_VIX_THRESHOLD` | `35.0`／`20.0` | VIX < 20.0 時 IV 下限放寬為 35%（`cc_open_iv_floor_pct(vix)`；VIX 缺值或無效取 45%） | `nexus_core/market_analysis/push_engine/cc_contract_screen.py` |
| `CC_CLOSE_REMINDER_WINDOW_ET`／`CC_CLOSE_EXECUTION_WINDOW_ET` | `09:55–10:00`／`10:00–10:15` | CC 平倉次交易日提醒與執行 ET 視窗 | `nexus_core/market_analysis/push_engine/cc_close_schedule.py` |
| `CC_STOP_RESTORE_WARNING` | 「平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單」 | CC 平倉卡首行紅字警示 | `nexus_core/market_analysis/push_engine/exits_hedge_cc.py` |
| `PARTIAL_PROFIT_FRACTION`／`PARTIAL_PROFIT_MIN_RATIO`／`PARTIAL_PROFIT_MAX_RATIO` | 1/3／0.25／0.40 | 部分停利比例與整股取整後的容許範圍（§2.28） | `nexus_core/market_analysis/push_engine/partial_profit.py` |
| `WALL_ROOM_PCT`／`MAX_PAIN_DEVIATION_PCT`／`PUT_BTO_MIN_DTE` | 1.5／15.0／14 | 部分停利觸發：CallWall 空間（嚴格小於）、高於 Max Pain 幅度（含）、PUT BTO 最小 DTE（含）（§2.28） | `nexus_core/market_analysis/push_engine/partial_profit.py` |
| `PROTECTED_STOP_MULT` | 1.002 | 停損保護本金的倍數（含），與通道 4 保本鎖定價一致（§2.28） | `nexus_core/market_analysis/push_engine/partial_profit.py` |
| `SYMBOL_LOAD_TIMEOUT_SECONDS`／`TICK_LOAD_BUDGET_SECONDS` | 30 秒／90 秒 | 部分停利資料載入的單一標的時限與每 tick 總時限（§2.28） | `nexus_core/services/partial_profit_inputs_service.py`、`nexus_core/cogs/trading/push_engine_profit_space.py` |
| `MAX_PAIN_MAX_AGE_SECONDS`／`UOA_SESSION_LOOKBACK` | 4 小時／60 分鐘 | 部分停利的 Max Pain 年齡上限、UOA 快取最早可接受寫入時點（收盤前）（§2.28） | `nexus_core/services/partial_profit_inputs_service.py` |
| `SPACE_RR_MIN`／`SPACE_STREAK_MIN` | 0.5／2 | 空間耗盡的首道壓力 R/R 上限（嚴格小於）與成立所需連續交易日數（§2.29） | `nexus_core/market_analysis/push_engine/space_exhaustion.py` |
| `SPACE_SWING_SESSIONS`／`EMA8_STREAK_MIN` | 10／2 | 結構低點回看根數、8 EMA 未站回所需連續天數（§2.29） | `nexus_core/market_analysis/push_engine/space_exhaustion.py` |
| 決策日誌保留期 | 90 天 | `push_engine_dry_run_log` 一律寫入；每日 03:00 ET 刪除交易日早於 90 天前的列（§3.8） | `nexus_core/database/push_engine_state.py` |
| `UPGRADE_DEBOUNCE_EOD_COUNT` | 3 | 升檔需連續成立的交易日收盤數 | `nexus_core/market_analysis/regime_profile.py` |
| `UNLOCK_MIN_BUFFER_PCT` | 1.0 | 選擇器的 SPX 緩衝門檻（嚴格大於；與 `UNLOCK_AGGRESSIVE_EQUITY_MIN_BUFFER_PCT` 相等） | `nexus_core/market_analysis/regime_profile.py` |
| `PROFILE_MODE_LOCKED`／`PROFILE_MODE_AUTO` | `LOCKED_CONSERVATIVE`／`AUTO_SWITCH` | 個人模式（固定保守／自動切換） | `nexus_core/market_analysis/regime_profile.py` |
| `_REGIME_OBSERVATION_TIMEOUT_SECONDS` | 60.0 | 收盤體制觀測逾時（秒），逾時視為未知 | `nexus_core/services/mdd_guard_service.py` |
| `DOWNGRADE_BUFFER_PCT`／`REENTRY_BUFFER_PCT` | `-0.35`／`0.50` | 遲滯警戒態緩衝下限、體制 B 回到 A 的收盤緩衝（%）（§2.4.1） | `nexus_core/market_analysis/regime_hysteresis.py` |
| `BUFFER_MISMATCH_TOLERANCE_PCT` | `0.05` | 跨面板緩衝不一致容差（百分點）（§2.4.1） | `nexus_core/market_analysis/spx_flip_buffer.py` |
| `CRITICAL_BUFFER_PCT`／`AGGRESSIVE_BUFFER_PCT` | `0.50`／`1.00` | 縮半區（嚴格小於）與積極區間（嚴格大於）門檻（%）（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `AGGRESSIVE_MAX_VTS` | `1.00` | 積極區間與遲滯警戒態的 VTS 上限（含）（§2.26、§2.4.1） | `nexus_core/market_analysis/regime_allocation.py` |
| `BOXX_FLOOR_BUFFER`／`BOXX_FLOOR_HY_THROTTLE`／`BOXX_FLOOR_REGIME_C`／`BOXX_FLOOR_HY_SYSTEMIC` | `0.15`／`0.20`／`0.30`／`0.40` | BOXX 下限（佔 NAV；`BOXX_FLOOR_NONE` = 0）（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `BOXX_UPPER_CONSERVATIVE`／`BOXX_UPPER_BUFFER`／`DEDRAG_TRIGGER_PCT` | `0.05`／`0.25`／`0.30` | BOXX 上限與去拖累門檻（佔 NAV）（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `BATCH_MIN_RATIO`／`BATCH_MAX_RATIO`／`DEDRAG_BATCH_RATIO`／`RECOVERY_BATCH_NAV_PCT` | `0.33`／`0.50`／`1/3`／`0.10` | 分批轉入比例（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `CORE_TARGET_REGIME_C`／`CORE_LEG_SPLIT` | `0.70`／`0.50` | 體制 C 核心總占比與兩腿均分（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `MAX_STOCK_SLOTS`／`MAX_TIER1_SLOTS`／`MAX_TIER2_SLOTS`／`MAX_STAGE0_PROBE_SLOTS` | `8`／`8`／`2`／`1` | 個股槽位硬頂與子上限（§2.25） | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `CROSS_TIER_OPEN_RISK_MAX_PCT`／`LEGACY_TIER1_MV_MAX_PCT`／`BREAKEVEN_LOCK_RATIO` | `0.010`／`0.40`／`1.002` | 跨層門檻（§2.25） | `nexus_core/market_analysis/push_engine/position_tiers.py` |
| `MAX_SUBSECTOR_STOCKS`／`SUBSECTOR_MAX_PCT`／`SECTOR_MAX_PCT` | `4`／`0.50`／`0.75` | 主題／板塊上限（§2.25） | `nexus_core/market_analysis/push_engine/correlation_caps.py` |
| `STAGE0B_MAX_DEV_20D_PCT`／`STAGE0B_MIN_RVOL_15M`／`STAGE0B_MIN_RR` | `12.0`／`1.5`／`0.60` | 第 0 段 B 提示門檻（§2.11） | `nexus_core/cogs/embed_builders/_x_channel_route.py` |
| `US10Y_TRIGGER_PCT`／`PROB_HIKE_TRIGGER_PCT` | `5.0`／`75.0` | 戰術緩衝宏觀條件（%）（§2.26） | `nexus_core/services/tactical_buffer_trigger_service.py` |
| `DEFAULT_MIN_TRADE_USD` | `500.0` | 輪動單最低交易金額（美元）（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `MIN_TRADE_NAV_PCT` | `0.01` | 整份輪動單最低行動金額占淨值比例（§2.26） | `nexus_core/market_analysis/regime_allocation.py` |
| `QUOTE_MAX_AGE_SECONDS` | `900` | 輪動決策接受的報價年齡上限（秒）（§2.26） | `nexus_core/services/core_rotation_service.py` |
| `HY_MAX_LAG_TRADING_DAYS` | `3` | HY OAS 最後觀測日可落後最新應有資料日的交易日數（含）（§2.26） | `nexus_core/services/core_rotation_service.py` |
| `MDD_MAX_LAG_TRADING_DAYS` | `1` | 回撤評估日與最新 `ok` 快照日可落後的交易日數（含）（§2.26） | `nexus_core/services/core_rotation_service.py` |
| `USER_TIMEOUT_SECONDS`／`TOTAL_TIMEOUT_SECONDS` | `15.0`／`60.0` | 輪動決策單一使用者／整段逾時（秒）（§2.26） | `nexus_core/cogs/trading/push_engine_core_rotation.py` |
| `_REFLECTED_RATIO`／`_FUNDING_RETENTION_DAYS` | `0.95`／`3` | 資金指令視為已反映的成交比例、帳本保留天數（§2.26） | `nexus_core/services/core_rotation_target_tracker.py` |
| `_CONFLICT_PP` | `5.0` | 固定目標股票比例與體制配置衝突的靜音門檻（百分點） | `nexus_core/services/allocation_drift_service.py` |
| `IPO_MAX_LISTING_TRADING_DAYS` | `60` | 新股輕倉事件例外上市交易日上限（不含，即 1–59 日）（§2.32） | `nexus_core/market_analysis/push_engine/ipo_light_event.py` |
| `IPO_MIN_MARKET_CAP_MILLIONS_USD` | `10,000.0` | 新股輕倉事件例外最低市值（百萬美元，即 $10B）（§2.32） | `nexus_core/market_analysis/push_engine/ipo_light_event.py` |
| `IPO_MAX_NOMINAL_PCT_NAV`／`IPO_MAX_RISK_PCT_NAV` | `1.5`／`0.15` | 新股輕倉事件例外單筆名目上限／最大止損風險上限（% NAV）（§2.32） | `nexus_core/market_analysis/push_engine/ipo_light_event.py` |
| `IPO_MIN_CALL_WALL_ROOM_PCT`／`IPO_MIN_RVOL_15M` | `2.0`／`1.5` | 新股輕倉事件例外上檔壓力牆最小空間（%）／15m 同時段 RVOL 下限（§2.32） | `nexus_core/market_analysis/push_engine/ipo_light_event.py` |
| `IPO_STOP_ATR15_MULT`／`IPO_STOP_MIN_PCT`／`IPO_STOP_MAX_PCT` | `2.5`／`2.0`／`8.0` | 新股盤中停損 ATR15 倍數／最小寬度／最大寬度（%）（§2.32） | `nexus_core/market_analysis/push_engine/ipo_light_event.py` |

### 體制參數組欄位（`RegimeRiskProfile`）

`*_dd`／`*_mdd` 為 ≤ 0 的小數，`*_pct`／`*_pct_nav` 為百分數，段位為股數。定義於 `nexus_core/market_analysis/regime_profile.py`。

| 欄位 | 基準 | 擴張 | 說明 |
| :--- | :--- | :--- | :--- |
| `mdd_yellow_dd` | −0.065 | −0.100 | MDD 黃燈線，亦為通道 4 MDD 封鎖與強平線 |
| `mdd_red_dd` | −0.090 | −0.140 | MDD 紅燈線與再武裝線 |
| `mdd_design_target_dd` | −0.100 | −0.160 | 設計目標（僅供顯示與文件，非保證） |
| `ch4_exempt_min_rolling_30d_mdd` | −0.025 | −0.045 | 通道 4 總經縮窗豁免的 MDD 下限（嚴格大於） |
| `ch4_macro_keep_min_rolling_30d_mdd` | −0.020 | −0.035 | 總經前夕低風險保留的 MDD 下限（嚴格大於） |
| `ch4_macro_keep_max_gap_loss_pct_nav` | 0.50 | 0.75 | 低風險保留的跳空損失上限（嚴格小於） |
| `ch4_macro_keep_min_gain_pct` | 無 | 1.5 | 浮盈保留例外門檻（另須 STOP MARKET 保護） |
| `ch1_max_slots`／`ch1_yellow_slots` | 2／1 | 3／2 | Tier 1 槽位（正常／黃燈） |
| `ch1_boxx_min_nav_pct` | 40 | 20 | 無執行期讀取端（BOXX 下限改由配置目標決定，§2.26） |
| `ch1_stage_shares` | (30, 40, 30) | (40, 35, 25) | 三段股數 |
| `ch1_yellow_stage1_shares` | 15 | 20 | 黃燈第一段股數 |
| `regime_a_max_equity_pct` | 60 | 80 | 體制 A 衛星權益上限（不含 BOXX 與 SPY／QQQ） |
| `stage0_max_tickers`／`stage0_max_single_pct` | 1／2.5 | 1／2.5 | 第 0 段探針檔數與單檔上限 |
| `stage0_max_total_pct` | 2.5 | 2.5 | 第 0 段探針合計上限 |
| `stage0_max_loss_pct_nav` | 0.20 | 0.20 | 第 0 段探針單筆虧損上限 |
| `rs_max_capital_pct` | 10 | 15 | RS 龍頭零股單檔資金上限 |
| `rs_risk_max_pct` | 10 | 7.5 | RS 龍頭零股停損寬度上限 |
| `rs_max_loss_pct_nav` | 1.0 | 1.1 | RS 龍頭零股單筆虧損上限 |
| `regime_b_max_total_pct`／`regime_b_boxx_min_nav_pct`／`regime_b_max_stop_loss_pct_nav` | 22／78／1.4 | 22／78／1.4 | 體制 B 雙軌上限（其中 BOXX 下限欄無執行期讀取端） |
| `regime_b_with_ch4_max_total_pct` | 25 | 35 | 體制 B 含通道 4 權益上限 |
| `ch4_max_nominal_pct` | 6 | 10 | 通道 4 名目上限 |
| `ch4_max_loss_pct_nav` | 0.30 | 0.60 | 通道 4 單筆虧損上限 |
| `ch4_breakeven_trigger_gain_pct` | 2.5 | 2.5 | 保本鎖浮盈門檻 |
| `ch4_max_hold_trading_days` | 3 | 4 | 時間停損天數 |
| `cc_open_delta_min`／`cc_open_delta_max` | 0.20／0.25 | 0.25／0.30 | CC 開倉 Delta 區間 |

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 命名假設（計畫預設值）

以下為本版採用的假設，不是從外部資料驗證出的事實，後續階段若調整須同步更新本節：

1. **SPY 作為 SPX 代理**：緩衝以 SPY 現貨對 SPY 口徑的 Gamma Flip 計算。
2. **UNKNOWN 一律 fail-closed**：輸入不足、深層破位但 VIX／VTS 未知、總經日曆未知，皆視為不放行。
3. **Tier-1／Tier-2 關鍵字與僅限美國**：總經事件需 `country` 為空字串或 `US` 才會列入；名稱以關鍵字（不分大小寫、子字串比對）分級。Tier-1 優先於 Tier-2。
4. **半日市定義**：`session_close_et < 16:00 ET`。收盤時間未知視為非半日市。
5. **冷卻鍵與階級**：`SignalRequest.scope` 非空時鍵為 `<SYMBOL 大寫>|<CHANNEL>|<scope>`，目前只有 STO P2 卡使用，scope 為 `<到期日>|<履約價>`；其餘請求維持 `<SYMBOL 大寫>|<CHANNEL>`（通道缺值時為空字串）；缺 symbol 則無鍵、不產生冷卻；階級見 §2.7。
6. **P2 與 P1 同樣受阻擋**：非白名單請求（含 P1、P2）受時段、黑窗、熔斷與冷卻規則；只有 P0 與白名單種類例外。
7. **DRY_RUN／LIVE 命名空間**：§3.3 狀態表中十二張帶 `mode` 的表以 `mode` 區隔，`push_engine_dry_run.py` 之排程狀態寫入維持 `DRY_RUN`（並以 `push_live_*` 去重鍵派發即時私訊），`LIVE` 供 T+1 停損旗標寫入、CC 平倉排程（`CcCloseSchedulerCog`）與 −3x 清倉排程（`Minus3xLiveSchedulerCog`）使用；停損鎖的讀取跨兩個命名空間（`has_long_stopout_any_mode`）；`push_engine_dry_run_log` 沒有 `mode` 欄，每一列皆為診斷稽核紀錄。
8. **惰性每日重置**：以 ET `session_date` 比對，無定時重置工作（見 §3.3）。

以下為通道評估器採用的計畫預設值（Q 編號為計畫文件的問題編號），同樣不是外部驗證出的事實，數值若調整須與程式常數同步：

9. **Q2（R/R）**：Tier 1 第一段 R/R 門檻採 1.50（`CH1_MIN_RR`），嚴格 2.20（`CH1_STRICT_MIN_RR`）僅在 `strict_mode` 時作為門檻，否則只記錄於備註；第二段固定 2.20。
10. **Q6（PSQ 動能）**：「PSQ」指 PowerSqueeze 動能。Tier 1 第一段要求 W、3D、D、65m 皆 $> 0$（嚴格採 $D > 0$，不接受 $D = 0$；D 為 Golden 色時放行但附備註）；第二段要求 D > 0 且顏色為淺藍（擴張）。
11. **Q16（第 0 段探針反彈）**：反彈 R/R ≥ 1.50（`STAGE0_MIN_REBOUND_RR`）、停損緩衝 2.0%（`STAGE0_STOP_BUFFER_PCT`）；規格範圍下界 1.5% 只記錄、不參與計算。
12. **Q17（RS 龍頭零股 P2）**：現價低於原 CallWall 0～2.0%（含容差）且尚未放量突破，才給 P2 逼近觀察。
13. **Q18（第三段牆緩衝）**：第三段現價須低於新 CallWall × (1 − 0.5%)。
14. **Q19（整手）**：Tier 1 以 100 股為整手（30／40／30）；第 0 段探針、RS 龍頭零股允許零股，並以備註提醒零股不得開 CC 或 −3x。
15. **Q25（財報）**：財報日與 ET 今日相差 0～2 個日曆日（≈ 48 小時）否決（Tier 1／第 0 段探針／RS 龍頭零股）；**僅通道 4** 為 0～3 個 ET 日曆日（`CH4_EARNINGS_LOCK_DAYS = 3`，≈ 72 小時）；財報日未知放行並附備註。
16. **通道執行端接線現況**：評估器是純函式，Tier 1（確認期）、**第 0 段探針（`STAGE0` 尾盤期）**、**RS 龍頭零股（`RS_LEADER` 確認期）**與**通道 4（`CH4_DUAL_RESONANCE` 確認期）**自選掃描皆已接線於 `push_engine_ch1.py`（§3.9）並透過 `/notif_settings` 即時派發 DM；追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`／`CH4`）之出場規則亦已接線於 `push_engine_dry_run.py`（§3.8）。RS 龍頭零股新倉目前停用（§2.12）。

以下為第四、五層（出場、CC、BOXX 與卡片）採用的計畫預設值，同樣不是外部驗證出的事實，數值若調整須與程式常數同步：

17. **Q11（−3x 底層對應）**：SQQQ → QQQ、SPXU → SPY、SOXS → SOXX；−3x 清倉的條件⑤取底層日線 SQZ 動能，大於 0 即觸發。
18. **Q12（CC 平倉）**：獲利 ≥ 50%、DTE ≤ 14、距財報 ≤ 48 小時三者任一即全數平倉（P0 `CC_CLOSE`）；程式沒有 75% 上限，也不分局部與全額。獲利百分比的量測基準由呼叫端定義（接線時須明訂）。
19. **Q13（BOXX 保留金）**：固定現金保留金已廢除；歸集只把 BOXX 補到配置下限（§2.16）。
20. **Q14（第 0 段時間停損）**：持有 ≥ 5 交易日轉泊 BOXX；第 3 日起反彈觸及 Flip 或第一道 CallWall 且無量能突破則提前了結；帶量收復 Flip 且帳面獲利時未滿 5 日不出場，只加註「提示併入右側第一段」。持有交易日數由呼叫端計算（天數慣例：以持有交易日數 $n$ 直接比較，$n = 5$ 即觸發）。
21. **Q15（盤後破底）**：開倉距今交易日數 $k \le 5$（含 5）才適用，收盤嚴格低於波段低點即排程次日砍倉；$k$ 的起算慣例與波段低點由呼叫端提供。
22. **Q22（排程卡色彩）**：排程卡為中性的資訊藍，不使用 P0 紅、P1 綠、P2 黃。
23. **Q26（CC 賣出距牆）**：現價須在 CallWall 下方 0～1.5%（含邊界）內，且持股 ≥ 100 股、`unlock_full_cc` 為真。
24. **不動作的表示法**：不動作的 `ExitDecision` 其 `priority` 為字串 `"NONE"`，`should_act` 為假；卡片建構函式只接受 `should_act` 為真且優先級相符的決策。

### 5.2 邊界條件

- **naive datetime 一律拒絕**：`to_et` 對不帶時區的時間拋出 `ValueError`，防火牆在白名單路徑也先轉換，因此白名單請求同樣會被拒。
- **視窗為半開區間**：10:00:00 屬於首輪例行限價執行期、不屬於開盤價差期；10:15:00 屬於動能缺口期、不屬於首輪例行限價執行期；15:20:00 屬於尾盤期。防火牆因此有三個新倉禁止視窗（開盤價差期、首輪例行限價執行期、動能缺口期），白名單排程執行不受限；`LONG_CALL` 通道 P1 新倉在 10:45–11:15 ET 為動能缺口期的例外（§2.31）。
- **非正規時段**：不在 `[session_open_et, session_close_et)` 內者阻擋，且此時不再檢查三個禁止視窗（if／elif 鏈）。
- **總經黑窗**：同一請求若落在多個事件的黑窗，只回報第一個命中的事件；日曆未知回報「總經日曆未知（fail-closed）」。
- **每日熔斷**：`active_trades_today >= 3` 即阻擋非白名單請求（原因 `每日 3 筆熔斷`）。只有實際送出的 P1 進場卡（`NEW_POSITION`／`ADD_POSITION`，含 T+1）計入；P2 觀察卡、−3x 清倉、CC 平倉等出場與排程執行都不占額度。
- **現金情境與第 3 筆通道 4 保留**：`classify_cash_scenario`：`現金 − Short Put 擔保金 ≥ 6.0% × NAV`（`CASH_SCENARIO_B_MIN_FREE_PCT`）為情境 B，否則為情境 A；現金、擔保金或 NAV 任一缺值／非有限／NAV ≤ 0 一律按 A。核心輪動卡不受此保留限制（§2.26）。非通道 4 的 P1 新倉／加碼在已用筆數 ≥ 上限（A = 1、B = 2）時阻擋，原因 `第 3 筆額度保留給通道 4（情境 X：非通道 4 上限 n 筆）`；通道 4 只受 3 筆熔斷限制。此保留規則不影響 P2、P0 與出場。`ADD_POSITION` 同樣計入額度與非通道 4 上限（決策 D18）：同日第 2／3 段加碼可能因此被拒，隔日加碼不受影響。配比對照：情境 A 為 1（BOXX 換現＋第 0 段探針／其他非通道 4）＋ 通道 4 保留；BOXX 賣出本身不另計數。
- **額度認領（原子）**：靜默防火牆放行後、送出前以 `claim_active_trade(user_id, mode, session_date, cap)`（單一條件式 UPSERT；通道 4 的 `cap` 為 3，其餘依情境）認領；認領回傳 `False` 或寫入例外即不推播（fail-closed），該筆記為 `SILENCED`。`notify()` 回傳 `False`（頻道關閉、去重命中）或尚未交給 `notify()` 即失敗時以 `release_active_trade` 退回；`notify()` 拋例外時 DM 可能已入列（去重鍵寫入在入列之後），**保留**認領（寧可多算，不讓已送達的卡片漏計）。推播引擎與 T+1 共用 `DRY_RUN` 命名空間計數。
- **單日理論保守止損上限**：`0.60%～0.90% NAV` 僅為理論值（只計第 0 段探針 `0.20%` 與通道 4 `0.30%` 的單筆上限）；Tier 1 沒有 %NAV 單筆上限，故此數字只作註記，並非系統強制限制。
- **−3x 停損鎖、同日停損鎖與 MDD 紅燈鎖**：`MINUS3X_BUY` 且 `has_long_stopout_today` 為真時阻擋；`has_long_stopout_today is not False` 且 `kind ∈ LONG_STOPOUT_BLOCKED_KINDS`（`NEW_POSITION`、`ADD_POSITION`）時阻擋（與 `active_trades_today` 無關）；`daily.mdd_red_lockout is not False` 且 `kind ∈ MDD_RED_LOCKOUT_BLOCKED_KINDS` 時阻擋。**此三條對 P0 與白名單亦生效**。
- **冷卻的覆寫與副作用**：
  - 冷卻僅在請求**放行**且有冷卻鍵時寫入新紀錄。
  - `silence_gate` 對允許且帶 symbol 的請求（**含白名單的 P0 與 EXIT**）都會產生 60 分鐘冷卻。
  - 因此 P0 EXIT 之後，同一冷卻鍵（同標的、同通道）的 P1／P2 會在 60 分鐘內被冷卻擋下（階級 P0 = 30 起跳，高於 P1 = 20 起跳與 P2 = 10 起跳）。這是**刻意行為**，避免緊急退場後立刻重新進場。
  - 冷卻只對同一鍵生效；白名單請求本身不檢查冷卻，所以不會被既有冷卻擋下。
- **路由器邊界**：緩衝剛好 −1.0% 不是 C（需嚴格低於）；剛好 0% 是 A；`unlock_full_cc` 在緩衝剛好 1.5% 時為假。VTS 剛好 1.00 不是 C。布林值輸入不被視為有效數值。
- **共通否決**：Max Pain 乖離以容差 $10^{-9}$ 比較；財報日未知不構成否決，只附備註「財報日未知，放行（請自行確認）」。財報日差距為 0～2 天否決，3 天放行（**通道 4 為 0～3 天否決、4 天放行**）；已過去的財報日（差距為負）不影響。GEX 年齡剛好 30 分鐘放行，超過才否決；年齡未知也否決。

**Tier 1 邊界**

- **BLOCKED 順序**：先判體制（須為 Regime A 且 `allow_channel1`），再判時窗（11:30–15:20 ET，半開區間），最後判段位。`held_stage` 不在 {None, 0, 1, 2}（例如 3、−1）一律 BLOCKED，不加碼。
- **結構失效線缺失即否決**：ATR15 缺失或 ≤ 0 否決；ATR15 有效但結構失效線缺失（或非有限值）也否決；唯一備援為 Tier 1 的遠端負 GEX PutWall 失效線（僅限距現價 > 3.0% 的負 GEX PutWall，且 ATR15、ATR1D 皆可得），其餘價位一律不代替。風險剛好等於現價 8% 放行，超過才否決（第三段覆寫合併停損後同樣受 8% 上限約束）。
- **全段位 Flip、VWAP 與選填防護**：第一、二、三段皆強制現價嚴格高於個股 Gamma Flip（且 Flip $> 0$）；`session_vwap` 缺失（未傳入、非有限或 ≤ 0）即否決（CH1／CH3 一律適用），存在時現價須 $\ge \text{session\_vwap} - \varepsilon$；若傳入 `momentum.m15` 須 $> 0$；`has_heavy_put_bto = True` 直接否決。`_resolve_sto_cap` 僅採計 `sto_cap_price > 0`，且非硬封頂提示僅保留 `strike > spot`。
- **牆距鎖**：空間 $< 1.5\%$ 否決，剛好 1.5% 放行；目標價為牆與 STO 上限的較小者，缺 STO 上限時只看牆。第三段維持套用牆距鎖（規格未明文排除）；第三段的 0.5% 牆緩衝恆被 1.5% 牆距鎖涵蓋，兩者並存。
- **偽突破鎖**：僅在「現價 ≤ 鎖定牆」時檢查（第二段的鎖定牆為原 CallWall，原 CallWall 無效時退回 `call_wall`；第一段為 `call_wall`；第三段不套用）。鎖定牆本身缺失或無效時，整個 Skew 鎖被略過（連 Skew 缺失也不否決）。Skew 百分位缺失否決；嚴格大於 90 才否決，剛好 90 放行。豁免條件為個股 Gamma Flip 有效、現價 ≥ Flip 且 CallWall 已向上重錨定，三者同時成立；豁免不能補救 Skew 缺失。
- **R/R 比較**：皆以 $\ge$ 門檻 $-\ \varepsilon$ 判定，剛好等於門檻放行。第三段不檢查 R/R，但仍計算並回報；第三段的 `rr` 以合併停損風險（$S - \text{Stop}_{\text{merged}}$）計算，與回傳的 `risk_per_share` 一致（風險或報酬 ≤ 0 時為缺值）。
- **加碼鎖**：0→1 鎖只在 `held_stage = 0` 時檢查（現價須高於第 0 段均價；持股已達 30 股則否決；目標為 30 減持股）；1→2、2→3 鎖缺均價（或停損）即否決。第三段另須 `unlock_full_cc` 為真，且停損取合併停損、風險 $= S - \text{Stop}_{\text{merged}}$（須 $\le 8.0\% \times S + \varepsilon$）。
- **輸出**：ENTRY 的優先級為 P1，進場價為現價；不回報資金佔比與最大虧損佔比；第二段回報原牆為突破牆。

**第 0 段探針邊界**

- **BLOCKED**：不在 15:20–15:40 ET、體制不開放第 0 段探針、已持有同標的（禁止攤平；代號不做大小寫正規化）、持有標的已達 1 檔，或任一紅線成立（§2.11），原因一併列出。同標的已持有時不再檢查檔數。
- **資料否決優先**：現價、NAV、前收、今開、盤中低點、ATR1D 非有限值，或現有第 0 段持倉佔比非有限／為負，或現價、NAV、ATR1D ≤ 0，立即回傳 VETOED，不再計算後續鎖。
- **鎖 1**：W 動能 > 0 或週線 RSI ≤ 30（含 30，兩者擇一）；基本面爆雷另外否決。
- **鎖 2／3**：殺幅剛好 1.2×ATR1D 放行；否決用停損寬度剛好 8.0% 放行、超過即否決；VTS 剛好 1.00 放行；現價 **≥** 當日 VWAP 放行（剛好等於不否決）；VWAP 缺失或 `≤ 0` 否決。
- **部位**：總額度餘額為 $2.5\% - u$，已超過時以 0 計；單筆 2.5%、虧損 0.2% NAV 之外，最大 15 股。零股允許，股數 < 1 否決；股數 < 10 仍可進場但附備註。實際停損風險 ≤ 0（停損不低於現價）時否決；`VETOED` 回報的風險與 R/R 為否決用停損的值，`ENTRY` 回報實際停損的值。

**RS 龍頭零股邊界**

- **判斷順序**：體制 → 已有 RS Leader 持倉（任何代號，含同一標的）→ 現價有效 → 鎖 1（W／3D／D 皆 > 0）→ 原 CallWall 有效 → 突破判定（未突破且逼近時：共通否決 → WATCH）→ 時窗 → 新 CallWall → 確認 STO 硬封頂 → 共通否決 → 防護（Flip 若傳入須站上、VWAP 缺失或現價低於即否決、15m 若傳入須 $> 0$、無重倉 Put BTO）→ ATR15 → 風險上限 → 股數。
- **WATCH 不受時窗限制**：逼近觀察在任何時間皆可產生；現價剛好等於原牆（距離 0）不算逼近，剛好 2.0% 算。放量突破但不在 11:30–15:20 ET 為 BLOCKED，不是 WATCH。
- **WATCH 須先通過共通否決**：落在逼近區間時先檢查共通否決（財報窗、資料品質、Max Pain 乖離 ≤ 25% 等），未通過回 VETOED 並附否決原因，通過才回 P2 WATCH（附共通否決備註）。
- **風險**：停損寬度剛好 10% 放行；RS 龍頭零股無結構失效線，也不計算 R/R。股數 = 10% NAV 與 1% NAV 風險兩者較小者，為 0 即否決。
- **STO 過濾**：`_resolve_sto_cap` 僅採計 `sto_cap_price > 0`（忽略非正數），且非硬封頂提示僅保留 `strike > spot`。

**通道 4 與 STO 封頂邊界**

- **體制與 MDD**：`buffer == -1.0%` 落於體制 B 淺負（`SHALLOW`），`VTS <= 1.00` 且 MDD 健康時 `allow_channel4 = True`；`buffer < -1.0% - 1e-9` 落於體制 B 深負（`DEEP`），`VTS <= 1.00` 且 MDD 健康時 `allow_channel4 = True` 且 `ch4_reduced_sizing = True`（減半零股 `4.0% / 0.20% NAV`），`VTS > 1.00` 時封鎖新倉但不強平既有部位；體制 C、MDD `YELLOW_COOLDOWN`／`RED_LOCKOUT` 或 `rolling_30d_mdd <= -6.5%` 觸發立即 P0 清倉。路徑 A、B、C 至第一道目標牆之實算 `R/R >= 1.00x`（含容差 $10^{-9}$）方准入；路徑 B 與 A 同時成立取 B；催化劑僅標註。
- **STO Call 三分桶與兩階段驗證**：僅 `CONFIRMED_HARD_CAP`（及顯式 `sto_cap_price`）納入 Tier 1／RS 龍頭零股／通道 4 天花板計算；`WEEKLY_PIN_NOISE`（DTE 0–2）、`INTRAWEEK_PRESSURE`（DTE 3–4）、`PROVISIONAL_CAP_WARNING`（盤中暫定）與 `PENDING_NEXT_DAY_OI`（待次日 OI）皆不阻擋進場；週五收盤僅解鎖 DTE $\le 4$，保留 DTE $\ge 5$ 紀錄；負數或布林 DTE 拋出 `ValueError`。
- **通道 4 總經與出場**：`evaluate_ch4_macro_overnight_flatten` 嚴格限定於交易日 `[close - 40m, close - 20m)`（常規 15:20–15:40 ET）觸發，盤外（如 13:30 UTC+8）永不觸發；停損寬度 $> 8.5\%$ 或可用股數 $< 1$ 即放棄；總經前夕保留例外（`CH4_MACRO_KEEP`）邊界為：30 日 MDD 恰為 $-2.0\%$ 不保留（仍 P0）、−15% 跳空損失恰為 $0.50\%$ NAV 不保留（仍 P0）；MDD 為正值視為無效而 fail-closed；部位名目 $\le 0$ 或 NAV $\le 0$ 視為無效而 fail-closed；MDD、NAV、名目、停損價任一缺值亦走 P0；保本卡每個持倉只送一次（記錄 `breakeven_notified_date`），送卡本身不鎖定；`push_engine_ch4_meta.breakeven_locked` 只由持倉同步依「已登記、涵蓋全部股數的 GTC_90 賣出 STOP 且停損價 $\ge \text{round}(\text{avg\_cost} \times 1.002, 2)$」寫入，為真時才不重複觸發並免除 T+3 時間停損。
- **百股超限轉正禁令**：百股佔 NAV 超過單一個股上限者（`can_merge_ch4_into_ch1`，§2.23）嚴禁轉正併入 Tier 1，維持通道 4 獨立運轉；通道 4 零股（`channel="CH4"`／`allow_inverse_3x=False`／`allow_covered_call=False`）嚴禁 CC 與 −3x 對沖。

**第四層（出場、避險、CC、BOXX）邊界**

- **−3x 清倉**：五項條件為 OR（§2.13）；VTS 剛好 1.00 不觸發 ①；緩衝剛好 −1.0% 觸發 ④；持有剛好 10 日觸發 ③；底層動能剛好 0 不觸發 ⑤。非 SQQQ／SPXU／SOXS 的代號一律不適用。所有輸入先清洗（布林、NaN、inf 皆視為缺失），缺失條件不判定也不觸發。
- **尾盤確認**：收盤剛好等於牆價不觸發（嚴格低於）；牆價無效者該項略過；只有 RS_LEADER 會檢查突破牆。
- **第 0 段時間停損**：$n = 5$ 觸發；$n = 3$ 或 4 才可能提前了結，且須「觸及 Flip／第一 CallWall」為真、`volume_breakout` 不是 `True`；收復 Flip 的註記只在「帶量收復且帳面獲利 > 0」時附加。
- **盤後破底**：$k = 5$ 適用、$k = 6$ 不適用；收盤剛好等於波段低點不觸發。
- **停損觸價**：最新價剛好等於停損價即觸及。
- **Tier 1／Tier 2 EMA 出場**：收盤剛好等於 8／21 EMA 不觸發；缺日線、缺現價或報價日期非本交易日為資料缺漏並重試（報價日期未知時仍採用該報價）；持股 1 股無法減半。
- **Tier 2 進場**：日線快取到期或 D 收盤與日線相差 $> 0.1\%$ 無訊號；停損寬度不足 2.0% 時下移至 $0.98P$；同一標的已有待登記卡不出卡。
- **Tier 2 升級**：清倉排程未過期、或逾期仍 `PENDING`／`REMINDED`，以及 Tier 1 已滿，皆不升級。
- **Regime C 分派**：`has_long_stopout_today` 只有明確為 `False` 才往下判斷；任何分支都不建議 `-3x`；任一持倉股數無效（NaN、負值、小數）視為資料未知（§3.6）。
- **CC 紅字**：只對 `BLOCKED_STOPOUT`、`ODD_LOT_ONLY`、`CORE_HEDGE` 三個分支可能出現；`has_active_cc` 為 `None`（未知）視同有進行中的 CC。
- **CC 賣出**：距牆為負（現價高於牆）不賣；剛好距牆 1.5% 賣；持股非整數值視為無效不賣。
- **CC 平倉**：獲利剛好 50%、DTE 剛好 14、距財報剛好 48 小時皆觸發；財報已過去（小時數為負）不觸發。
- **BOXX 歸集**：可補金額剛好等於整份最低行動金額即歸集；買入股數 < 1 不歸集；任一輸入缺失即不歸集。
- **核心輪動**：邊界條件與 fail-closed 規則見 §2.26。

**第五層（卡片）邊界**

- **關鍵欄位缺失即拒絕出卡**：進場價、停損價、股數、資金調度缺失或不合理一律拋 `CardRefused`，不渲染 nan、不以預設值代替（§3.7）。
- **P1 進場卡**：資金調度的買入股數必須等於評估的目標股數；最大虧損佔 NAV 優先取評估結果，缺失時才以 NAV 重算，兩者皆不可得顯示「缺值」。
- **P1 CC 卡**：零股一律拒絕；僅接受動作 `CC_SELL`；紅字取自決策的 `red_line`，決策未帶時退回卡片常數 `CC_CANCEL_STOP_LINE`。
- **時間**：`generated_at` 必須帶時區，naive datetime 拋 `ValueError`（非 `CardRefused`）；頁尾為固定的 UTC+8 時間（換算自 ET，冬夏令的 ET 時刻對應見 §3.4）。

### 5.3 與既有規格之差異對照

本引擎**不修改**任何既有閘門；下表所列既有規格全部維持原樣，兩者並存。推播引擎 v2.2 已於線上即時派發 DM（經 `services/notification_dispatcher.notify()` 依 `/notif_settings` 之 `push_engine_p0_risk`、`push_engine_p1_entry`、`push_engine_p2_watch` 控制，並以 `push_live_*` 去重鍵防止重複；見 §5.4），差異如下：

| 項目 | 既有規格 | 本引擎（v2.2） | 備註 |
| :--- | :--- | :--- | :--- |
| 大盤危機判定 | `SHORT_GAMMA_CRITICAL`：VIX > 20、VTS ≥ 1.0、現貨 < Flip（來源為程式 `nexus_core/market_analysis/index_microstructure.py` 的 `get_market_regime()`；體制概述見 [`01_regime_routing_matrix.md`](01_regime_routing_matrix.md)） | Regime C：緩衝 < −1.0%、VIX ≥ 22、VTS > 1.00 | 本引擎的門檻較深（C 需破位逾 1%），淺負 Gamma 區落在 Regime B |
| 財報鎖 | 3 天（`_EARNINGS_PRE_EVENT_BUFFER_DAYS = 3`，`nexus_core/market_analysis/dynamic_rollover/constants.py`；僅用於機會成本輪動候選，`opportunity_cost.py`；左側／做空條件五另有「距財報 > 3 天」描述） | Tier 1／第 0 段探針／RS 龍頭零股為 48 小時（ET 日曆日 0～2 天，`EARNINGS_LOCK_DAYS = 2`）；僅通道 4 為 72 小時（0～3 天，`CH4_EARNINGS_LOCK_DAYS = 3`） | 本引擎沿用 `EARNINGS_ISOLATION_DAYS` |
| 冷卻 | **已無**：既有推播不再強制 4 小時冷卻（原 `scan.py` 的 `COOLDOWN_HOURS` 已隨 NRO 期權掃描推播移除；原本殘留的雜訊過濾模組也已刪除） | 60 分鐘（可被更高階級升級覆寫） | 冷卻鍵與階級見 §2.7 |
| −3x 出場 | SPY 收復 Flip（`spy_spot >= gamma_flip`，即緩衝 ≥ 0%）、VTS < 1.00 或持有 ≥ 10 交易日，任一成立即觸發次日無條件平倉（`evaluate_minus3x_exit`，`regime_hedge_sizing.py`，PR #287） | 在既有三項之外追加兩項 OR：緩衝 ≥ −1.0%（`MINUS3X_EXIT_MIN_BUFFER_PCT`；涵蓋範圍比 Flip 邊界寬，等於提早清倉）、底層日線 SQZ 動能 > 0（`evaluate_minus3x_liquidation`，`exits_hedge_cc.py`） | 本引擎先呼叫既有函式再追加條件，不改寫它；既有函式的行為不變。體制 C 不開放 −3x（路由器與分派皆不建議，§3.1、§3.6）。**使用者於 `/notif_settings` 開啟 `push_engine_p0_risk` 時以推播引擎為準（D11）**：動態轉倉引擎不再推送 `EXIT_MINUS3X`（偵測到出場訊號或使用者有未結案的 LIVE 清倉排程時整輪回傳空，排程讀取失敗 fail-closed 亦回傳空）；關閉 `push_engine_p0_risk` 時保留既有行為（見 §5.5） |
| CC 平倉 | 既有的權利金衰減停利（`COVERED_CALL_PROFIT_LOCK`）已**只剩現金擔保賣權（CSP）**：權利金衰減 $(\text{入場權利金} - \text{現價權利金}) / \text{入場權利金}$ 達 50% 局部 BTC 50%、達 80% 全額 BTC，另 DTE ≤ 1 末日結算強制 100% BTC（`_HOLDING_DTE_FORCED_SETTLEMENT_THRESHOLD`）（`_COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT`、`_COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT`，`nexus_core/market_analysis/dynamic_rollover/constants.py`）；舊的短 CALL 衰減 50% 全額平倉分支已退役，短 CALL 一律由本引擎的排程單一訊號涵蓋 | 獲利 ≥ 50%（`CC_CLOSE_PROFIT_PCT`）、DTE ≤ 14（`CC_CLOSE_MAX_DTE`）或距財報 ≤ 48 小時（`CC_CLOSE_EARNINGS_HOURS`），三者任一即全數平倉；不分局部與全額；同合約在 5 個交易日內不因同一組觸發種類重推（見 §2.15） | 新規則的 DTE 門檻為 ≤ 14，並新增財報 48 小時條件；獲利百分比的量測基準由呼叫端提供，不保證與既有的權利金衰減同義。早期草案的「50%～75%」標籤在程式中沒有 75% 的上限 |
| 報酬風險比（R/R） | 2.2（`_ROOM_RISK_MULTIPLIER`，`nexus_core/market_analysis/room_threshold.py`） | Tier 1 第一段 `CH1_MIN_RR` 1.50（嚴格模式 2.20），第二段 2.20；第 0 段探針反彈 R/R 1.50；RS 龍頭零股不用 R/R | Tier 1 第一段門檻低於既有 2.2，屬計畫預設值（Q2），嚴格達標與否記錄於備註 |
| 擠壓進場部位 | 擠壓 T1／T2／T3 為 1%／1.5%／2.5%（[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md) §4） | Tier 1 三段為 30／40／30 股（合計 100 股） | 前者是 NAV 比例，後者是股數；兩者並存、互不取代 |
| 左側超跌判定 | 現價 ≤ VWAP − 1.5×ATR15（`_LEFT_ENTRY_VWAP_ATR_MULT`，[`03_left_side_mean_reversion_ironclad.md`](03_left_side_mean_reversion_ironclad.md)） | 第 0 段探針：max(前收, 今開) − 盤中低點 ≥ 1.2×ATR_1D（仍須觸及支撐） | 前者量測現價相對當日（session）VWAP 的負乖離（以 15 分 ATR 為單位），後者量測當日殺幅（以日線 ATR 為單位）；不同規則集 |
| Skew 門檻 | 擠壓影子旗標 `sv_f_skew`：Skew 百分位 ≥ 80（`SHADOW_SKEW_PCTL`，僅紀錄、不參與判定） | Tier 1 偽突破鎖：Skew 百分位 > 90 否決（可被豁免） | 影子旗標是前向觀察、通道鎖是進場閘門，門檻刻意不同 |
| Max Pain 門檻 | 擠壓影子旗標 `sv_f_mp`：到期 ≤ 2 日、淨 GEX 為正且現價高於 Max Pain 逾 3%（僅紀錄） | 共通否決：現價分母偏離 > 15%（Tier 1／第 0 段探針）；RS 龍頭零股為 Max Pain 分母正乖離 > 25%；通道 4 為現價分母偏離 > 18.0%（近 20 日低點 > 22.0%） | 影子旗標較敏感；通道的 15%／25%／18%／22% 為硬否決 |
| VTS 倒掛否決 | VTS ≥ 1.10 否決（[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md)） | Regime C 以 VTS > 1.00 為其中一鎖 | 兩者用途不同：前者否決擠壓進場，後者為體制分界 |

再次強調：既有閘門（`SHORT_GAMMA_CRITICAL`、財報 3 天、擠壓進場的 VTS ≥ 1.10 否決等）**一概不變**；v2.2 新引擎的即時推播已上線並受 `/notif_settings` 三大推播引擎頻道控制（`push_engine_p0_risk`、`push_engine_p1_entry`、`push_engine_p2_watch`）。目前執行期已接線 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描（§3.9）、Tier 2 進場、8／21 EMA 出場與升級 Tier 1（§2.14、§2.25）、追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`）體制 C 與尾盤／盤後出場規則（`evaluate_tail_confirmation`、`evaluate_rs_leader_regime_exit`、`evaluate_stage0_time_stop`、`evaluate_post_close_breakdown` 與次日 `ACTION_BREAKDOWN_EXECUTE` 執行）、通道 4 盤中持倉守護（依路徑 +3.0%／+2.5% 的保本卡、體制 C／MDD 強平）、總經尾盤平倉、T+3 排程、體制 C 分派、BOXX 歸集、−3x 實推排程（`Minus3xLiveSchedulerCog`）、CC 平倉排程（`CcCloseSchedulerCog`）、STO 階段 1–2b 驗證（§3.8）及 T+1 突破進場／觀察卡收斂（`push_live_t1_*`）；僅 Tier 1 部分輸入來源與體制 C 核心 −3x 分支仍待後續補齊（§5.4、§5.5）。

### 5.4 後續階段補齊事項

- **已上線實推（LIVE）之項目**（移除僅乾跑／雙旗標限制，由 `/notif_settings` 三大頻道獨立控制，並採送達後寫入冷卻）：
  1. **`push_engine_p0_risk`**（`LEFT_TAIL`、`preset_immune`）：體制 C 分派（`push_live_regime_c_`）、追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`）尾盤確認與體制 C／第 0 段時間停損／破底出場及 Tier 1／Tier 2 日線 21 EMA 全數出清（`push_live_pos_exit_`，Tier 1 含 `CH4` 持倉）、通道 4 盤中強平／保本卡（`CH4_ACTION_BREAKEVEN_LOCK`，依路徑 +2.5%／+3.0%，不鎖定）、多頭停損觸價卡與通用停損鎖卡（`push_live_stopout_`／`push_live_stopout_any_`，§2.14）／總經尾盤平倉（`push_live_ch4_p0_`）與 T+3 時間停損（`push_live_ch4_timestop_`）、排程預執行提醒與執行（`push_live_action_reminder_`、`push_live_action_execution_`，含 `ACTION_BREAKDOWN_EXECUTE`）、以及 `Minus3xLiveSchedulerCog` −3x 無條件清倉 P0／提醒／執行／逾期／資料缺失卡（`push_live_minus3x_*`）。
  2. **`push_engine_p1_entry`**（`UPSIDE_CAPTURE`）：Tier 1 右側准入買點（`push_live_ch1_p1_`，含引擎部位第 2／3 段加碼卡與 Tier 2 升級 Tier 1 加碼卡）、**Tier 2 進場卡**（`push_live_tier2_p1_`，§2.25）、**第 0 段探針（`STAGE0`）尾盤試單**（`push_live_ch2_p1_`）、**RS 龍頭零股（`RS_LEADER`）體制 B 小倉突擊**（`push_live_ch3_p1_`，新倉停用中、不發送，§2.12）、**通道 4 路徑 A／B（`CH4_DUAL_RESONANCE`）與路徑 C（`CH4_PEAD`）**進場卡（`push_live_ch4_p1_`；含體制 B 深負 `VTS <= 1.00` 減半零股 `4.0% / 0.20% NAV`）、**CC 賣出卡**（`push_live_cc_sell_`，§2.15），以及自 `IntradayScanPipeline` 收斂而來之 **T+1 確認突破進場卡**（`push_live_t1_p1_`）。
  3. **`push_engine_p2_watch`**（`INTEL`）：Tier 1 回踩埋伏與即期週選釘住觀察（`push_live_ch1_p2_`）、**Tier 2 日線 8 EMA 觀察／處置卡**（`push_live_tier2_ema8_`，§2.14）、**Tier 1 日線 8 EMA 卡與 21 EMA 提醒卡**（`push_live_tier1_ema8_`／`push_live_ema21_reminder_`）、**8/21 EMA 資料缺漏提醒**（`push_live_ema_data_gap_`）、**RS 龍頭零股逼近觀察**（`push_live_ch3_p2_`，新倉停用中、不發送，§2.12）、**T+1 確認突破觀察／升級觀察卡**（`push_live_t1_p2_`／`push_live_t1_fund_`）、**STO 盤中暫定封頂警示卡**（`push_live_sto_p2_`）、**翻多前哨「蓄力強勢股觀察」卡**（`push_live_preflip_p2_`）、BOXX 歸集卡（`push_live_boxx_`）及核心輪動卡（`push_live_core_rotation_`；體制 C 防守走 `push_engine_p0_risk`）。
  4. **其他既有實推項目**：30D 滾動回撤守門（`mdd_guard_service.py` 與 `risk_portfolio_downside`）、T+1 實推卡體制 A 資金／槽位規則（`wall_break_entry.py`）、Covered Call 次交易日平倉排程（`CcCloseSchedulerCog`，經 `trim_covered_call` 推播）、以及 `08:45 ET` 盤前 STO 階段 2b OI 驗證（於 NYSE 交易日且 `is_memory_safe()` 時無條件執行）。
- **仍待後續階段補齊之項目**：
  1. **Tier 1 缺少之真實資料來源**：Tier 1 的 UOA 掃單階梯（目前僅以影子評估蒐集「假設 UOA 通過」樣本，§3.9）、CallWall 向上重錨定仍無來源（段位持倉均價只在加碼路徑由引擎部位提供，§3.9）。
  1a. **UOA 掃單階梯缺口報告（待使用者決定，未更動任何資料源）**：`push_engine_ch1.py` 把 `uoa_call_sweep_ladder` 固定傳 `False`，第 1 段因此恆缺 UOA 掃單階梯，Tier 1 自選掃描實際不會出 `ENTRY`。**原因**：唯一的 UOA 來源是 `detect_uoa`，其結果由 `IntradayScanPipeline` 每 30 分鐘寫入、並由 `/x` 雷達（`radar_data.py`）按需寫入 `uoa_{SYM}` 快取，內容為逐合約的日彙總（volume、OI、ratio、paced_ratio、最新成交與買賣價、`action`、`intent`），沒有成交時間序列、也沒有逐筆 aggressor；記錄僅帶由成交量推斷的 `trade_type` 標籤（sweep／block，`uoa_detector.py`），並非真實的 sweep／跨交易所旗標；而「掃單階梯」需要多筆跨交易所、依序打 ask、履約價遞升的逐筆資訊，因此無法判定。**三個替代方案（擇一，待使用者選擇）**：(1) 代理規則：同一到期日 $\ge 2$ 檔 ATM～微 OTM Call、`action` 屬 ask 側 BTO、`paced_ratio` 達門檻且履約價遞增，可行但有偽陽性，建議先以影子模式驗證；(2) 導入提供 sweep 旗標的逐筆 OPRA 供應商，需新增成本與 `rate_gate` 配額；(3) 改為可選附註，或維持影子模式（Tier 1 實際出卡依賴 T+1 突破卡）。
  1b. **其他延後項目**：(a) 軟排序的「假跌破修復」附註**未實作**（延後，目前沒有對應程式）；(b) Tier 1 第 2／3 段已經由浮盈加碼閘門接線（§2.27），Tier 2 升級沿用第 2 段（§2.25）；(c) `/x` 面板（`cogs/embed_builders/_x_channel_route.py`）現已把 `d_color` 與 `d_green_dot` 傳入路徑 A 判定，因此 $D < 0$ 的 Golden 情境與推播引擎一致；但 `d_prev` 仍沒有資料來源（未傳入），且 `/x` 仍不評估路徑 C，故路徑 C 上 `/x` 可能顯示未達標，而推播引擎已准入。
  1c. **路徑 A 綠點與 `d_prev`**：正式環境 `d_prev` 未被填入，`D < 0` 時只有 `Golden` 色能放行路徑 A；綠點依核可決定須 $D > 0$（已含於 $D > 0$ 條件），不放寬到 $D \le 0$。
  2. **已知語意與殘留限制**：(a) 體制 C 分派不建議任何 −3x；(b) 體制 C 的持倉視圖排除 BOXX、SQQQ、SPXU、SOXS、PSQ、SH，只持有這些標的的使用者會走 `NO_LONG`（已改以 `get_holding_quantities_strict` 嚴格讀取股數，缺值走保守分支並記 `EXIT_DATA_INVALID`）；(c) 10:00 執行的排程動作（−3x 清倉、通道 4 時間停損、破底清倉）屬出場，**不**認領額度、不占每日 3 筆熔斷額度；(d) `mark_long_stopout` 不增加 `active_trades_today`（新倉另由同日停損鎖擋下）；體制 C 分派的停損旗標以 `has_long_stopout_any_mode` 跨命名空間讀取（讀取失敗視為已停損）；(e) 控制面日誌查詢僅掃描 `_CONTROL_EVENT_KINDS`（上限 5000 列）；(f) 總經日曆採嚴格讀取，失敗以「空事件且日曆未知」交給防火牆 fail-closed；(g) `log_dry_run` 自身寫入失敗會被狀態層吞掉，不影響 `notify()` 即時派發。

### 5.5 即時派發架構與頻道控制政策

推播引擎 v2.2 已全面解除全域乾跑與環境變數雙旗標限制（`PUSH_ENGINE_LIVE_ENABLED` 與 `PUSH_ENGINE_LIVE_MINUS3X_ENABLED` 已移除），改採**集中式通知頻道授權模型**，且遷移 `v106` 已將舊版自選推播頻道（`advisory_entry_signal`、`alpha_price_volume_watch`、`alpha_wall_break`）退役，T+1 突破推播亦收斂至統一推播引擎頻道：

1. **單一頻道授權（`/notif_settings`）**：所有即時 DM 皆經 `services/notification_dispatcher.notify()` 依序執行「頻道開關 → 去重讀取（`push_live_*` 前綴，由 `database/cache.py` 每日清理白名單管理）→ 入列持久化 DM 佇列 → 寫入去重旗標」。`push_engine_p0_risk`（`preset_immune`）、`push_engine_p1_entry` 與 `push_engine_p2_watch` 為各自決策家族之唯一開關；關閉頻道不做 I/O、不寫去重旗標，且 `_gate_and_record` 僅在 `notify()` 回傳 `True` 時才寫入冷卻（§3.8）。
2. **決策日誌**：`push_engine_dry_run_log` 一律寫入（保留 90 天），沒有環境變數開關（需 v100、v101、v103 遷移已套用）。STO 封頂紀錄（`upsert_sto_cap`）從不受任何日誌開關控制。
3. **−3x 無條件清倉與動態轉倉優先權（D11／D14／D16）**：
   - `Minus3xLiveSchedulerCog`（`cogs/trading/minus3x_live_scheduler.py`）只要於 leader 實例、通過 `is_memory_safe()` 且為 NYSE 交易日即自動運作，透過 `/settings` 之 `minus3x_live_scheduler` 盤中掃描開關門控評估與執行（全員關閉早停，DB 讀取失敗回 `None` 重試），並透過 `push_engine_p0_risk` 頻道派發 P0 決策／提醒／執行／逾期／資料缺失（D16）卡（`push_live_minus3x_*`）；使用者關閉 `push_engine_p0_risk` 時排程改標 `CANCELLED` 不推播。
   - **推播引擎優先（D11）**：`market_analysis/dynamic_rollover/regime_hedge.py` 直接檢查 `is_notification_enabled(user_id, "push_engine_p0_risk")`；當使用者開啟該頻道且符合下列任一情況時，體制避險整輪回傳空：（a）存在執行日在「前一個 NYSE 交易日起」之未結案 LIVE `MINUS3X_LIQUIDATE` 排程（排程讀取失敗 fail-closed 同樣回傳空）；或（b）既有 `evaluate_minus3x_exit()` 觸發出場訊號（`exit_decisions` 非空，抑制舊版 `EXIT_MINUS3X` 卡並避免於出場日建議新增 −3x）。
   - **熔斷（D14）**：LIVE 執行與逾期卡屬出場，不占 `LIVE` 命名空間當日新倉熔斷額度。
   - **已知限制**：`minus3x_live_state` 只回看前一交易日，連續多日停機時中間日子不另送卡；尾盤評估完成即視為整日完成（issue #311-6，§2.13）。
4. **盤中掃描開關與跨排程一致性**：`PushEngineDryRunCog`、`CcSellPhase`、`Ch1DryRunPhases`（受 `push_engine` 控制）、`CcCloseSchedulerCog`（受 `cc_close_scheduler` 控制）與 `Minus3xLiveSchedulerCog`（受 `minus3x_live_scheduler` 控制）皆在 `/settings` 預設為開啟 `True`，僅在對應開關關閉時略過掃描與發卡，不改變既有資料庫讀取失敗 fail-closed 重試語意（詳見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md) §2.1）。
5. **未接線分支（待補齊輸入轉接，目前不會產出實推卡）**：Tier 1 UOA 掃單階梯與第 2／3 段段位加碼，仍待補齊對應資料源（見 §5.4）。

#### 「自動切換」的注意事項、停用與回滾

「自動切換」為預設，不新增實推家族，但會改變已上線的 MDD 守門門檻與 T+1 准入卡（§2.24）。須知：

1. **停損鎖與熔斷的現況**：同日任一筆多單停損（任一命名空間）即鎖住所有通道的新倉、加碼與 −3x 買入，嚴於「單日停損 2 筆才鎖」。當日 3 筆熔斷由 P1 進場卡送出前的原子認領累加（含 T+1）；`mark_long_stopout` 不增加熔斷計數。
2. 確認 v105 與 v112 遷移已套用（`regime_profile_state`、`user_settings.regime_profile_mode_choice`）。

- **停用**：逐一使用者在 `/settings` 改選「固定保守」，無須部署。進場參數立即回基準；**MDD 門檻不會立即恢復基準**，已在擴張守門組的使用者要等某次收盤回撤回到 −6.5% 以上且非紅燈鎖定才換回。
- **回滾版本的風險**：舊版程式不讀 `regime_profile_state`。若啟用後回滾，`guard_profile = 'AGGRESSIVE'` 且回撤介於舊版基準紅線（比本版的 −9.0% 更緊）與 −14.0% 的使用者（紅燈仍武裝時）會立刻被判紅燈。停用功能應改選「固定保守」，不要回滾版本；回滾前須先確認 `regime_profile_state` 沒有任何 `guard_profile = 'AGGRESSIVE'` 的列。`v112` 之後在 `/settings` 所做的選擇不會回寫舊欄位 `regime_profile_mode`，回滾後舊版程式讀到的仍是舊值。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/push_engine/router.py`：`route_regime()`、`compute_spx_buffer_pct()`、`is_channel4_force_liquidate()`、`RegimeDecision`（第二層體制路由，含體制 B 淺負／深負分區與通道 4 強平判定）。
- `nexus_core/market_analysis/push_engine/position_tiers.py`：`check_new_stock_slot()`、`evaluate_tier2_gate()`、`size_tier2_order()`、`evaluate_tier2_upgrade()`、`rank_weakest_tier1()`（§2.25；測試 `nexus_core/tests/unit/test_position_tiers.py`）。
- `nexus_core/market_analysis/push_engine/tier2_signal.py`：`evaluate_tier2_signal()`、`is_tier2_positive()`、`ema_series()`（§2.25，測試 `nexus_core/tests/unit/test_tier2_signal.py`）。
- `nexus_core/services/tier2_inputs_service.py`：`load_tier2_daily_bars()`／`load_validated_daily_frame()`（已收盤日線，測試 `nexus_core/tests/unit/test_tier2_inputs_service.py`）。
- `nexus_core/cogs/trading/push_engine_tier2.py`：`Tier2EntryPhase`、`check_tier2_upgrade()`（測試 `nexus_core/tests/unit/test_push_engine_tier2_entry.py`、`test_push_engine_tier2_card.py`、`test_push_engine_tier2_upgrade.py`；EMA 出場接線在 `push_engine_dry_run.py`，測試 `test_push_engine_tier2_ema_exit.py`、`test_push_engine_tier1_ema_exit.py`、`test_migration_v117_tier1_ema_exit_state.py`）。
- `nexus_core/services/stock_slot_service.py`：`check_stock_slot()`（實盤進場路徑共用的 8 檔硬頂檢查，§2.25）
- `nexus_core/market_analysis/regime_allocation.py`：`resolve_allocation_zone()`、`resolve_allocation_target()`、`format_allocation_target()`、`plan_core_rotation()`、`plan_regime_c_trim()`、`plan_boxx_sweep()`、`rotation_plan_violations()`、`plan_entry_funding()`（§2.26、§2.16）
- `nexus_core/market_analysis/regime_hysteresis.py`、`nexus_core/market_analysis/spx_flip_buffer.py`、`nexus_core/market_analysis/push_engine/regime_overlay.py`、`nexus_core/services/regime_state_service.py`、`nexus_core/database/migrations/v126_add_regime_close_hy_oas_tier.py`：收盤遲滯狀態機、跨面板緩衝與盤中套用（§2.4.1）
- `nexus_core/services/tactical_buffer_trigger_service.py`：戰術緩衝宏觀條件（§2.26）
- `nexus_core/market_analysis/push_engine/correlation_caps.py`、`nexus_core/services/stock_classification_service.py`、`nexus_core/services/stock_correlation_service.py`：主題／板塊額度（§2.25）
- `nexus_core/services/stop_reconciliation_service.py`：持倉面板停損單核對（§2.30）
- `nexus_core/services/core_rotation_service.py`：`load_rotation_market_context()`、`load_live_market_context()`、`resolve_user_allocation()`、`fund_entry()`、`decide_core_rotation()`（§2.26）
- `nexus_core/services/core_rotation_target_tracker.py`：目標識別追蹤與同日資金指令帳本（§2.26）
- `nexus_core/cogs/trading/push_engine_core_rotation.py`：核心輪動卡與 BOXX 歸集卡派發（§2.26）
- `nexus_core/database/core_rotation_state.py`、`nexus_core/database/migrations/v114_add_core_rotation_state.py`：盤中 C 日期與輪動每日紀錄（§3.3）。
- `nexus_core/database/regime_close_daily.py`、`nexus_core/database/migrations/v113_add_regime_close_daily.py`：收盤體制序列讀寫 `save_regime_close()`／`load_regime_closes()` 與資料表（由 `nexus_core/services/mdd_guard_service.py::run_mdd_eod_job` 寫入，§2.26；測試 `nexus_core/tests/unit/test_regime_close_recorder.py`、`nexus_core/tests/unit/test_migration_v113_regime_close_daily.py`）。
- `nexus_core/market_analysis/push_engine/silence_gate.py`：`evaluate_silence_gate()`、`active_macro_blackout()`、`evaluate_ch4_macro_blackout()`、`evaluate_ch4_macro_overnight_flatten()`、`classify_macro_tier()`、`signal_rank()`、`cooldown_key()`（第一層靜默防火牆，含通道 4 Tier-1 48h→8h 縮窗豁免與可執行尾盤平倉）。
- `nexus_core/market_analysis/push_engine/clock.py`：ET 視窗常數、`is_within()`、`is_half_day()`、`tail_core_time()`、`post_close_scan_time()`、`tail_confirm_window_for_date()`、`tail_confirm_window_utc8_label()`、`last_regular_session_before()`、`utc8_window_label()`、`session_anchor_date()`。
- `nexus_core/market_analysis/push_engine/common.py`：`evaluate_common_vetoes()`、`max_pain_premium_pct()`、`max_pain_deviation_from_price_pct()`、`risk_reward_ratio()`、`MomentumSnapshot`、`EntryEvaluation`、`ExitDecision`（第三層共用積木，含 `d_catalyst_momentum_ok`、價基 Max Pain 偏離與 `ch4_max_pain_limit_pct` 的 18%／22% 上限）。
- `nexus_core/market_analysis/push_engine/sto_cap.py`：`classify_sto_dte_bucket()`、`create_intraday_sto_cap()`、`review_sto_cap_post_market()`、`verify_sto_cap_next_day_oi()`、`unlock_if_friday_close()`、`effective_confirmed_sto_cap()`、`StoCapRecord`（STO Call DTE 三分桶與兩階段 OI 驗證狀態機，測試 `nexus_core/tests/unit/test_push_engine_sto_cap.py`）。
- `nexus_core/market_analysis/push_engine/channel1_right_side.py`：`evaluate_channel1()`、`Ch1Inputs`（Tier 1 右側三段式建倉，測試 `nexus_core/tests/unit/test_push_engine_channel1.py`）。
- `nexus_core/market_analysis/push_engine/ch1_mechanisms.py`：`slow_bull_stage1_exempt()`、`compute_retest()`、`classify_pin_noise()`、`spot_geometry()`（Tier 1 附加機制）。
- `nexus_core/cogs/trading/push_engine_ch1.py`、`nexus_core/services/push_engine_ch1_inputs.py`：Tier 1／第 0 段探針／RS 龍頭零股／通道 4（含 `STAGE0`、`RS_LEADER` 與 `CH4_DUAL_RESONANCE`）自選掃描與即時派發（含盤中 STO 初檢寫入）及市場輸入轉接層（含 `session_vwap`、`sto_cap_records` 與第 0 段探針日線／15m 尾盤反轉／治理旗標輸入）。
- `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py`：v106 遷移，清理已退役舊版自選推播頻道列，完成 T+1 突破與自選推播至推播引擎頻道之收斂。
- `nexus_core/database/migrations/v101_add_t1_metrics_and_opex_reeval.py`：`push_engine_opex_reeval` 表。
- `nexus_core/database/migrations/v103_add_sto_cap_and_ch4_state.py`：v103 遷移，建立 `push_engine_sto_caps` 與 `push_engine_ch4_meta` 表與索引。
- `nexus_core/database/migrations/v107_push_engine_position_sync.py`：v107 遷移，建立 `push_engine_entry_cards` 進場卡帳本與索引，並為 `push_engine_positions` 補齊 `ch4_path`、`stop_price`、`call_wall_at_entry`、`put_wall_at_entry`、`entry_low`、`source`、`entry_card_id`、`breakeven_notified_date`（測試 `nexus_core/tests/unit/test_migration_v107.py`）。
- `nexus_core/services/push_engine_position_sync.py`：持倉同步純規劃器 `plan_position_sync()`、`anchor_entry_trade_date()`、`breakeven_locked()` 與寫入／鏡像輔助（`apply_position_sync()`、`mirror_t1_sends()`、`mirror_cc_flags()`、`mark_breakeven_notified()`；§3.8.1，測試 `test_push_engine_position_sync.py`、`test_push_engine_position_sync_phase.py`）。
- `nexus_core/services/push_engine_ch4_pathc_inputs.py`：通道 4 路徑 C 市場輸入載入層 `load_path_c_market_data()`（財報 T0、跳空、ORB60、IV crush、RVOL、新 UOA 與排除週選 CallWall；唯讀、缺值為 `None`，測試 `test_push_engine_ch4_pathc_inputs.py`）。
- `nexus_core/market_analysis/push_engine/partial_profit.py`、`nexus_core/services/partial_profit_inputs_service.py`、`nexus_core/cogs/trading/push_engine_profit_space.py`、`nexus_core/database/migrations/v118_add_partial_profit_state.py`：盤後部分停利建議（§2.28，測試 `test_partial_profit.py`、`test_push_engine_partial_profit.py`）。
- `nexus_core/market_analysis/push_engine/space_exhaustion.py`、`nexus_core/services/space_exhaustion_inputs_service.py`、`nexus_core/cogs/trading/push_engine_profit_space.py`、`nexus_core/database/migrations/v119_add_space_exhaustion_state.py`：空間耗盡、8 EMA 連續天數與優先輪動候選通知（§2.29，測試 `test_space_exhaustion.py`、`test_push_engine_space_exhaustion.py`）。
- `nexus_core/market_analysis/push_engine/gap_stop.py`、`nexus_core/cogs/trading/push_engine_gap_stop.py`、`nexus_core/database/gap_stop_state.py`、`nexus_core/database/migrations/v120_add_push_engine_gap_washout.py`：盤前跳空洗盤與隔夜停損單稽核（§2.30，測試 `nexus_core/tests/unit/test_push_gap_stop_rules.py`、`test_push_gap_stop_wiring.py`）。
- `nexus_core/cogs/trading/push_engine_cc_sell.py`：CC 賣出卡盤中階段 `CcSellPhase`（§2.15，測試 `test_push_engine_cc_sell_wiring.py`）。
- `nexus_core/services/dte5_wall_service.py`：`load_dte5_call_wall()`、`load_entry_call_wall()`、`EntryWall`（DTE ≥ 5 CallWall 載入、薄牆判定與短快取，§2.9.1；測試 `test_dte5_wall.py`、`test_push_engine_dte5_wall_entries.py`）。
- `nexus_core/services/intraday_scanner_gate.py`、`nexus_core/database/intraday_scanner_registry.py`、`nexus_core/database/intraday_scanners.py`：盤中背景掃描排程開關註冊表、快取 CRUD 與統一非同步門控輔助（`push_engine`、`cc_close_scheduler`、`minus3x_live_scheduler` 等 10 項）。
- `nexus_core/market_analysis/push_engine/capital_guard.py`：`ch1_limits()`、`count_regime_a_slots()`、`evaluate_regime_a_capital()`、`check_regime_b_cap()`、`is_high_price_leader()`、`can_merge_ch4_into_ch1()`、`available_equity_budget()`、`compute_ch4_shares()`、`is_mid_price()`、`regime_b_line()`（體制 A／B 資金與槽位守門及跨通道預算／通道 4 零股計算，測試 `nexus_core/tests/unit/test_push_engine_capital_guard.py`）。
- `nexus_core/market_analysis/push_engine/entry_sizing.py`：`resolve_sizing_limits()`、`compute_daily_stop()`、`size_entry()`（§2.27 上限、停損與股數三取小，測試 `nexus_core/tests/unit/test_entry_sizing.py`、`test_entry_sizing_engine.py`、`test_entry_sizing_t1.py`）。
- `nexus_core/services/entry_sizing_service.py`：`load_entry_sizing_inputs()`（日線 ATR、10 日結構低點與四巫日，測試 `nexus_core/tests/unit/test_entry_sizing_service.py`）。
- `nexus_core/market_analysis/push_engine/ch1_scoring.py`：`score_ch1_candidate()`、`rank_ch1_candidates()`、`is_high_option_liquidity()`（Tier 1 動態評分與中價位期權流動性加分）。
- `nexus_core/services/option_liquidity.py`：`load_option_liquidity()`（22–45 DTE ATM Call 買賣價差查詢，逾時 10 秒 fail-closed）。
- `nexus_core/market_analysis/push_engine/cc_contract_screen.py`：`select_cc_contract()`（CC 開倉合約篩選）。
- `nexus_core/market_analysis/push_engine/cc_close_schedule.py`：`cc_profit_pct()`、`should_schedule_cc_close()`、`schedule_phase()`、`reminder_request()`、`execution_request()`（CC 平倉排程純函式）。
- `nexus_core/cogs/trading/cc_close_scheduler.py`、`nexus_core/cogs/embed_builders/alert_embeds/cc_close_alerts.py`：LIVE CC 平倉次日排程 Cog 與預告／執行 Embed。
- `nexus_core/cogs/trading/minus3x_live_scheduler.py`：−3x 清倉實推 Cog（由 `/notif_settings` `push_engine_p0_risk` 控制）；舊版出口抑制在 `nexus_core/market_analysis/dynamic_rollover/regime_hedge.py`，未結案排程查詢為 `database/push_engine_state.py::has_open_action()`，測試 `nexus_core/tests/unit/test_minus3x_live_scheduler.py`。
- `nexus_core/market_analysis/mdd_guard.py`、`nexus_core/services/mdd_guard_service.py`、`nexus_core/market_analysis/mdd_lockout_policy.py`：30D 滾動回撤守門純邏輯、服務與紅燈攔截／出場轉 BOXX 原則。
- `nexus_core/market_analysis/push_engine/channel2_stage0.py`：`evaluate_channel2()`、`Ch2Inputs`（第 0 段探針第 0 段 A 超跌反轉探針｜軌道 2A，測試 `nexus_core/tests/unit/test_push_engine_channel2.py`）。
- `nexus_core/market_analysis/push_engine/channel3_rs_leader.py`：`evaluate_channel3()`、`Ch3Inputs`（RS 龍頭零股小倉突擊，測試 `nexus_core/tests/unit/test_push_engine_channel3.py`）。
- `nexus_core/market_analysis/push_engine/channel4_catalyst_rebound.py`：`evaluate_channel4()`、`evaluate_channel4_path_c()`、`score_ch4_candidate()`、`rank_ch4_candidates()`、`Ch4Inputs`、`Ch4PathCInputs`、`CatalystEvidence`（通道 4 戰術零股，路徑 A／B 與路徑 C，測試 `nexus_core/tests/unit/test_push_engine_channel4.py`）。
- `nexus_core/market_analysis/push_engine/exits_positions.py`：`evaluate_tail_confirmation()`、`evaluate_rs_leader_regime_exit()`、`evaluate_stage0_time_stop()`、`evaluate_post_close_breakdown()`、`detect_long_stop_touches()`、`evaluate_ch4_breakeven_lock()`、`evaluate_ch4_time_stop()`、`evaluate_ch4_regime_or_mdd_exit()`、`evaluate_tier2_ema_exit()`、`StopOrderView`（第四層持倉出場，測試 `nexus_core/tests/unit/test_push_engine_exits_positions.py`）。
- `nexus_core/market_analysis/push_engine/exits_hedge_cc.py`：`evaluate_minus3x_liquidation()`、`dispatch_regime_c()`、`RegimeCDispatch`、`HoldingView`、`evaluate_cc_sell()`、`evaluate_cc_close()`、`evaluate_cc_pin_risk()`、`CcPinRisk`（第四層 −3x 清倉、體制 C 分派（含 CH4 嚴禁 −3x／CC 隔離）、CC 與 BOXX，測試 `nexus_core/tests/unit/test_push_engine_exits_hedge_cc.py`）。
- `nexus_core/market_analysis/push_engine/card_payload.py`：`build_p0_card()`、`build_p1_card()`、`build_cc_sell_card()`、`build_p2_card()`、`build_regime_c_card()`、`build_schedule_card()`、`boxx_shares_to_fund()`、`CardRefused`（第五層卡片內容，含通道 4 P0／P1 與 `STO_PROVISIONAL_CAP` P2 卡，測試 `nexus_core/tests/unit/test_push_engine_cards.py`）。
- `nexus_core/cogs/embed_builders/push_engine_embeds.py`：`build_push_p0_embed()`、`build_push_p1_embed()`、`build_push_p2_embed()`、`build_push_schedule_embed()`（卡片資料轉 `NexusEmbed`，只負責版面、不發送）。
- 排程與即時派發執行層（§3.8）：`nexus_core/cogs/trading/push_engine_dry_run.py`（含 `_gate_and_record`、`_evaluate_rs_leader_regime_c_positions`、`_pos_tail_node`、`_pos_verify_node`、`_phase_ch4`、`_ch4_tail_macro_node`、`_ch4_verify_node`、`_sto_post_close_node` 與盤前 `run_preopen_sto_oi_verification`）及 `nexus_core/cogs/trading/pre_market.py`（08:45 ET 盤前無條件於交易日且 `is_memory_safe()` 時呼叫 `run_preopen_sto_oi_verification`）；排程契約見 [`docs/platform/08_scheduled_jobs_and_background_pipelines.md`](../platform/08_scheduled_jobs_and_background_pipelines.md)。
- `nexus_core/tests/unit/test_push_engine_ch2_ch3_wiring.py`、`nexus_core/tests/unit/test_push_engine_ch1_inputs.py`：第 0 段探針／RS 龍頭零股執行期掃描、持倉出場規則接線、送達後冷卻與輸入轉接層單元測試。
- `nexus_core/market_analysis/dynamic_rollover/margin_defense.py`、`nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py`：動態轉倉同步強制通道 4／零股嚴禁 −3x 反向 ETF 對沖（`is_inverse_3x_hedge_allowed_for_asset()`、`_is_ch4_or_inverse_banned()`、`_is_odd_lot_long()`，並排除於 `HEDGE`／`STOP_SHORT` 板塊權重；CC 禁令由 `exits_hedge_cc.py` 的 `dispatch_regime_c()` 與 `evaluate_cc_sell()` 執行），並保留既有的 `EARNINGS_ISOLATION_DAYS`、`TIER1_PSQ_MIN_PCT`、`TIER1_PSQ_MAX_PCT`、`evaluate_minus3x_exit()`、`MINUS3X_ETF_SYMBOLS`、`CORE_HEDGE_MIN_SHARES`、`STOP_SHORT_*` 與 `NET_DELTA_FLOOR_PCT`。
- `nexus_core/tests/unit/test_push_engine_common.py`、`test_push_engine_router.py`：共通否決與路由器的單元測試。
- `nexus_core/market_analysis/regime_profile.py`：`RegimeRiskProfile`、`select_regime_profile()`、`effective_entry_profile()`、`guard_profile_of()`（雙模式參數組與選擇器狀態機，測試 `nexus_core/tests/unit/test_regime_profile.py`、`test_regime_profile_iron_laws.py`）。
- `nexus_core/services/regime_profile_service.py`、`nexus_core/database/regime_profile_state.py`、`nexus_core/database/migrations/v105_add_regime_profile.py`：生效參數組唯讀服務、狀態表讀寫與遷移（收盤寫入在 `services/mdd_guard_service.py`）。
- `nexus_core/market_analysis/rsi_reentry.py`：既有的 `WEEKLY_RSI_OVERSOLD`（第 0 段探針鎖 1 沿用）。
- `nexus_core/cogs/trading/push_engine_long_call.py`、`nexus_core/database/long_call_state.py`、`nexus_core/database/migrations/v122_add_push_engine_long_call_state.py`、`v123_add_long_call_close_all_sent.py`、`v125_add_long_call_close_all_pending.py`：Long Call 進出場接線與狀態表（§2.31）。
- `nexus_core/database/push_engine_state.py`：每日計數、持倉、CC 旗標、冷卻、排程動作、乾跑日誌、OpEx 重估、STO 封頂驗證與通道 4 中繼資料的 CRUD。
- `nexus_core/database/migrations/v100_add_push_engine_state.py`：v100 遷移，建立六張狀態表與索引。
- `nexus_core/market_analysis/index_microstructure.py`：既有的深層破位常數與 `is_deep_breakdown_triple_lock()`、`compute_gamma_flip_breach_pct()`。
- `nexus_core/market_analysis/push_engine/ipo_light_event.py`：`count_listing_trading_days()`、`compute_ipo_stop()`、`size_ipo_light_order()`、`ipo_needs_room_wall()`、`evaluate_ipo_light_event()`（§2.32 新股輕倉事件例外純函式評估器；測試 `nexus_core/tests/unit/test_ipo_light_event.py`）。
- `nexus_core/services/ipo_event_inputs_service.py`：`load_ipo_profile_meta()`、`load_ipo_rvol_15m()`（§2.32 唯讀輸入載入層；測試 `nexus_core/tests/unit/test_ipo_event_inputs_service.py`）。
- `nexus_core/cogs/trading/push_engine_ipo_event.py`：`IpoLightEventPhase`（§2.32 確認期評估與推播接線；測試 `nexus_core/tests/unit/test_push_engine_ipo_event.py`）。
