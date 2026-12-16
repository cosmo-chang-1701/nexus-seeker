# 動態自適應波動率空間門檻技術規格書

## 1. 核心哲學與適用市場環境

本系統早期的「空間門檻」——進場前要求標的距目標位須保留的獲利空間——是散落在七個位置的固定百分比：四個具名常數（$5\%$ ×3、$3.5\%$ ×1）與三處硬編碼（`spot * 1.05` ×2、`5.0` ×2）。

固定百分比的根本缺陷是**它與標的自身的波動率完全無關**。對單日 ATR 僅 $0.8\%$ 的公用事業股，$5\%$ 是一個月都走不到的天花板，等同於永久封鎖；對單日 ATR 達 $4\%$ 的高波動科技股，$5\%$ 連一根日線的振幅都吃不掉，等同於沒有任何盈虧比保護。同一個數字在兩端都是錯的。

`constants.py` 曾附有一段校準備註坦承左側 $3.5\%$ 門檻「宣稱風報比 3:1，但該推導只在現價幾乎正好貼齊 Put Wall 時成立」——在條件二允許的密著帶上界 $+1.5\%$ 處，實際風報比僅 1.41。這是固定門檻失效的直接證據，也是本規格書存在的原因。

本模型改以「該標的實際要冒的下行風險」與「該標的單日波幅」共同推導門檻，讓 2.2:1 的盈虧比成為結構性保證，而非在特定價位上的巧合。

**適用市場環境**：全域。兩套進場鐵律（左側均值回歸、做空破位）與六態 Regime 路由分類器共用同一條演算法（原右側動能鐵律已於 2026-10-04 退役；`/x` 分析中心的 GEX 欄位自 2026-11 起不再使用公式 A／B，見 §5 第 8 點）。共用的是**演算法**而非常數值——各站點仍各自獨立呼叫、各自持有輸入，路由層與進場確認層的職責邊界不因此被破壞。

---

## 2. 數學模型與量化推導

### 2.1 公式 A：方向性空間門檻

$$\text{Threshold}_{\text{dynamic}} = \max\Big(2.2 \times \text{Risk}_{\text{actual}},\; 1.5 \times \text{ATR}_{1D\_pct},\; 0.035\Big)$$

三項各自回答一個獨立的問題，取最大值代表「三道防線中最嚴格者說了算」：

1. $2.2 \times \text{Risk}_{\text{actual}}$：**盈虧比要求**。獎酬須達實際風險的 2.2 倍。
2. $1.5 \times \text{ATR}_{1D\_pct}$：**波幅覆蓋要求**。空間至少須涵蓋 1.5 個單日波幅，否則一天的隨機遊走就能把目標位走完。
3. $0.035$：**絕對底線**。任何情況下都不低於 $3.5\%$，涵蓋極低波動標的與資料缺失情境。

其中 $\text{Risk}_{\text{actual}}$ 的推導依部位方向鏡像：

| | 多頭（LONG） | 做空（SHORT） |
| :--- | :--- | :--- |
| 停損參考 | $\text{Stop} = \text{PutWall} - 0.5 \times \text{ATR}_{15m}$ | $\text{Stop} = \text{CallWall} + 0.5 \times \text{ATR}_{15m}$ |
| 實際風險 | $\text{Risk} = \dfrac{\text{Spot} - \text{Stop}}{\text{Spot}}$ | $\text{Risk} = \dfrac{\text{Stop} - \text{Spot}}{\text{Spot}}$ |
| 獎酬參考位 | Call Wall（上行空間） | Put Wall（下行空間） |

$$\text{ATR}_{1D\_pct} = \frac{\text{ATR}_{1D}}{\text{Spot}}$$

**墊片倍數 $0.5$ 必須與引擎實際執行的停損一致**：`anti_washout.py` 軌道一的 `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT` 就是 $0.5$。$\text{Risk}_{\text{actual}}$ 量的是「現價到引擎真正會掛的那一條停損」的距離，兩者一旦脫鉤，$2.2:1$ 就從可驗證的實際盈虧比退化成無法驗證的保守下界。

**牆體拓撲異常時的替代墊片**：若 LONG 的 $\text{Stop} \ge \text{Spot}$（Put Wall 資料異常高於現價，即牆體拓撲逆轉），改用 $\text{Spot} - 2.0 \times \text{ATR}_{15m}$；SHORT 的 $\text{Stop} \le \text{Spot}$ 時鏡像同理。此墊片沿用呈現層既有的「PutWall 異常降級」慣例，不另立第二套邏輯。

$\text{Risk} < 0$ 時夾為 $0$——停損落在進場價的錯誤一側時數學上退化，該項不應反向壓低門檻。

### 2.2 公式 B：牆體緩衝雙邊界

**三種剖面統一量「停損距離」，不是牆距**：

$$\Delta S_{\text{stop}} = \frac{|\text{Spot} - \text{Stop}|}{\text{Spot}}, \qquad \text{Stop} = \text{Wall} \mp 0.5 \times \text{ATR}_{15m}$$

與公式 A 的 $\text{Risk}_{\text{actual}}$ 是**同一條停損、同一個推導**。這道閘門要防的是「停損被日內雜訊掃掉」，那取決於停損離進場價多遠，不是牆離進場價多遠。左側尤其必須如此——條件二本來就要求現價密著 Put Wall，牆距在設計上趨近於零，量牆距會把「現價正好貼齊 Put Wall」這個教科書級的理想進場點判為過窄。

$$\text{通過} \iff m_{\text{low}} \times \frac{\text{ATR}_{15m}}{\text{Spot}} \le \Delta S_{\text{stop}} \le 0.08$$

- **下界（依剖面分流，$\times \text{ATR}_{15m}$）**防「停損落在日內雜訊帶內」，即遭做市商 Liquidity Sweep 洗出場。這是條件三的 $2.2 \times \text{Risk}$ **完全沒有定價**的風險，故必須獨立成閘門。
- **上界（絕對 $8\%$，不分剖面）**是純粹的絕對風險兜底。

**為何上界不能用 ATR 縮放**（這是實測推翻的早期設計，$1.8 \times \text{ATR}_{1D}$）：

1. **重複定價**。它與條件三的 $2.2 \times \text{Risk}$ 在防同一件事（牆太遠 = 風險太大），而條件三已對該風險做了**連續**定價（要求等比例更多的上行空間）；ATR 上界等於同一個風險收第二次費，且第二次是**二元否決**。
2. **量綱錯誤**。$\text{ATR}_{1D} = 0.8\%$ 的低波標的，可接受帶寬僅 $1.05\%$，而 \$100 標的的履約價間距是 \$2.50（$2.5\%$）。**帶寬窄於一個履約價間距**時，GEX 牆能否落進帶內純屬運氣——那不是風控，是抽籤。

| 現價 | 履約價間距 | $\text{ATR}_{1D}$ | 舊上界帶寬 | 帶內可容納履約價數 |
| :--- | :--- | :--- | :--- | :--- |
| \$100 | \$2.50 | $0.8\%$ | $1.05\%$ | **0.42** |
| \$100 | \$2.50 | $1.8\%$ | $2.36\%$ | **0.94** |
| \$200 | \$5.00 | $1.8\%$ | $2.36\%$ | **0.94** |

### 2.3 公式 C：破位追空次級節點空間

$$\text{NextStrikeSpace} = \frac{\text{Spot} - \text{NextPutPeak}}{\text{Spot}} \ge 2.0 \times \text{ATR}_{1D\_pct}$$

$\text{NextPutPeak}$ 為現價下方第一個顯著負 GEX 節點（做市商順勢助跌拋壓的落點），取「現價下方、GEX 為負、絕對曝險最大」的履約價。公式 C 只判定**目標空間**、不含停損項；「收復剛跌破的 Put Wall」是論點失效訊號，SHORT_ENTRY 的實際倉位停損以頂牆錨點 $+ 0.5 \times \text{ATR}_{15m}$ 與出場引擎停損取較遠者計算（見 [`07_short_side_breakdown_ironclad.md`](07_short_side_breakdown_ironclad.md) §2.6）。

### 2.4 ATR 量綱折算

美股單日 390 分鐘 = 26 根 15 分鐘 K 棒，依隨機遊走平方根法則：

$$\text{ATR}_{15m} \approx \frac{\text{ATR}_{1D}}{\sqrt{26}} \approx \frac{\text{ATR}_{1D}}{5.099}$$

真實 15m K 棒 ATR 優先；缺失時由日線 ATR 折算；兩者皆無則視為缺失並觸發降級。

### 2.5 公式 D：晴空萬里有效目標天花板擴展 (Blue-Sky Effective Target Ceiling)

$$
\text{EffTarget} = \begin{cases}
\max\big(\text{CallWall},\; \text{High}_{60d},\; \text{Spot} + 3.0 \times \text{ATR}_{1D}\big) & \text{若 } \text{Spot} \ge \text{High}_{60d} \times (1 - 0.02) \\
\text{CallWall} & \text{否則}
\end{cases}
$$

標的貼近或突破 60 個交易日高點時，上方沒有存量 OI 可形成有效 Call Wall——裸 Call Wall 反映的是**流動性真空**，不是**真實阻力**。此時改以 60 日高點與 $3.0 \times \text{ATR}_{1D}$ 外推的動態目標取代之，解鎖創新高標的的趨勢追價權限；未貼近前高時 $\text{EffTarget} = \text{CallWall}$，即現行行為不變。

$\text{High}_{60d}$ 須先經 `shift(1)` 排除當日高點（防前視偏差），需要至少 61 根日線才視為有效，資料不足一律 fail-safe 回傳 $0.0$。

**降級規則**：

| 情境 | 行為 |
| :--- | :--- |
| $\text{High}_{60d}$ 與 $\text{ATR}_{1D}$ 皆缺失 | 退回裸 $\text{CallWall}$（即現行行為），標記 `is_degraded` |
| 僅 $\text{High}_{60d}$ 缺失 | 觸發判定**刻意 fail-open**（無從驗證是否貼近前高，寧可多算一次擴展，也不要因單純抓取失敗把可能正在創新高的標的誤判為封頂），自 $\max()$ 剔除該項 |
| 僅 $\text{ATR}_{1D}$ 缺失 | 觸發判定正常進行，自 $\max()$ 剔除該項 |

**單一權威、三個消費端**：本公式實作於 `room_threshold.py`（而非任一 `dynamic_rollover/` 情境模組），因為 Regime IV 封頂判定（`regime_classifier.py`）、B&H 持倉「已抵達目標區」顧問告知（`advisory_mode.py`）與左側進場價位（`intraday_pipeline/entry_advisor.py::_compute_long_levels`）三處都要用同一個天花板定義（見 §5 第 12 點）——這正是本規格書當初把 7 處固定百分比收斂成單一權威演算法的同一個理由，分散實作必然漂移。原列的右側六重鐵律條件三已隨右側鐵律退役（2026-10-04），`PYRAMID_ADD` 加碼條件改由擠壓規則判定，兩者皆不再消費本公式。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start["compute_dynamic_room_threshold(spot, stop_wall, atr_15m, atr_1d, direction)"]
    Start --> SpotCheck{"Spot 有效?"}
    SpotCheck -- 否 --> FloorOnly["門檻 = 3.5% 絕對底線<br/>is_degraded = True<br/>degrade_reason = 數據缺失（現價）"]

    SpotCheck -- 是 --> RiskCheck{"stop_wall 與 ATR₁₅ₘ 皆有效?"}
    RiskCheck -- 否 --> DropRisk["Risk 項剔除<br/>記錄缺失欄位"]
    RiskCheck -- 是 --> CalcStop["LONG: Stop = Wall − 0.5×ATR₁₅ₘ<br/>SHORT: Stop = Wall + 0.5×ATR₁₅ₘ<br/>(0.5 ≡ 軌道一 _MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT)"]
    CalcStop --> TopoCheck{"Stop 落在現價的錯誤一側?"}
    TopoCheck -- 是 --> Fallback["改用 Spot ∓ 2.0×ATR₁₅ₘ"]
    TopoCheck -- 否 --> RiskPct
    Fallback --> RiskPct["Risk = |Spot − Stop| / Spot，夾為非負"]

    DropRisk --> AtrCheck
    RiskPct --> AtrCheck{"ATR₁D 有效?"}
    AtrCheck -- 否 --> DropAtr["ATR₁D 項剔除<br/>記錄缺失欄位"]
    AtrCheck -- 是 --> AtrPct["ATR₁D_pct = ATR₁D / Spot"]

    DropAtr --> MaxOp
    AtrPct --> MaxOp["門檻 = max(可得項..., 3.5% 底線)<br/>binding_term = RISK / ATR_1D / FLOOR"]
    MaxOp --> DegradeCheck{"有任何缺失欄位?"}
    DegradeCheck -- 是 --> Degraded["is_degraded = True<br/>組裝繁中 degrade_reason<br/>供展示層原樣輸出"]
    DegradeCheck -- 否 --> Clean["is_degraded = False"]

    Degraded --> Out["回傳 RoomThreshold"]
    Clean --> Out
    FloorOnly --> Out
```

公式 D：`resolve_effective_target(spot, call_wall, high_60d, atr_1d)` 決策流程：

```mermaid
flowchart TD
    Start2["resolve_effective_target(spot, call_wall, high_60d, atr_1d)"]
    Start2 --> SpotCheck2{"Spot 有效?"}
    SpotCheck2 -- 否 --> Fail["target = 0.0<br/>is_degraded = True"]

    SpotCheck2 -- 是 --> BothMissing{"High_60d 與 ATR_1D<br/>皆缺失?"}
    BothMissing -- 是 --> BareCallWall["退回裸 CallWall<br/>(現行行為)<br/>is_degraded = True"]

    BothMissing -- 否 --> NearHighCheck{"High_60d 缺失?<br/>(fail-open) 或<br/>Spot >= High_60d × 0.98?"}
    NearHighCheck -- 否 --> BareCallWall2["is_blue_sky = False<br/>target = CallWall<br/>(現行行為不變)"]

    NearHighCheck -- 是 --> BuildCandidates["候選集合 = {CallWall,<br/>High_60d (若有效),<br/>Spot + 3.0×ATR_1D (若有效)}"]
    BuildCandidates --> HasCandidates{"候選集合非空?"}
    HasCandidates -- 否 --> Fail2["target = 0.0<br/>is_degraded = True"]
    HasCandidates -- 是 --> TakeMax["target = max(候選集合)<br/>is_blue_sky = True<br/>缺項則 is_degraded = True"]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_ROOM_RISK_MULTIPLIER` | `2.2` | 盈虧比要求：獎酬須達實際風險的 2.2 倍 | `nexus_core/market_analysis/room_threshold.py` |
| `_ROOM_ATR_1D_MULTIPLIER` | `1.5` | 空間至少須涵蓋 1.5 個單日波幅 | `nexus_core/market_analysis/room_threshold.py` |
| `_ROOM_ABSOLUTE_FLOOR_PCT` | `0.035` ($3.5\%$) | 絕對底線，任何情況下都不低於此值 | `nexus_core/market_analysis/room_threshold.py` |
| `_ROOM_STOP_ATR_15M_MULTIPLIER` | `0.5` | 停損墊片 $\text{Stop} = \text{Wall} \mp 0.5 \times \text{ATR}_{15m}$；**必須**與 `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT` 同步 | `nexus_core/market_analysis/room_threshold.py` |
| `_ROOM_STOP_FALLBACK_ATR_15M_MULTIPLIER` | `2.0` | 牆體拓撲異常時的替代墊片 | `nexus_core/market_analysis/room_threshold.py` |
| `_BREAKDOWN_NEXT_STRIKE_ATR_1D_MULTIPLIER` | `2.0` | 破位追空次級節點空間之最低倍數 | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_LOWER_MULTIPLIERS["RIGHT"]` | `2.5` | Regime III 右側動能態的停損距離下界倍率 | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_LOWER_MULTIPLIERS["LEFT"]` | `0.5` | Regime I 左側接刀態；**必須 $\le$ 停損墊片倍數**，否則貼牆進場恆不通過 | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_LOWER_MULTIPLIERS["SHORT"]` | `2.5` | Regime V 破位追空態；測距對象為上方阻力牆 | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_MAX_STOP_DISTANCE_PCT` | `0.08` ($8\%$) | 停損距離的**絕對**上限兜底，不隨 ATR 伸縮 | `nexus_core/market_analysis/room_threshold.py` |
| `_LEGACY_BUFFER_MAX_PCT` | `0.05` ($5\%$) | ATR 兩項皆缺時退回的舊版單邊上限 | `nexus_core/market_analysis/room_threshold.py` |
| `_BARS_PER_SESSION` | `26.0` | 美股單日 390 分鐘 / 15 分鐘 = 26 根 K 棒 | `nexus_core/market_analysis/room_threshold.py` |
| `_ATR_14_PLACEHOLDER` | `0.01` | `EnhancedWatchlistMetrics.atr_14` 因 `gt=0.0` 無法寫 0 的佔位值，須視為缺失 | `nexus_core/market_analysis/room_threshold.py` |
| `_BLUE_SKY_ATR_MULTIPLIER` | `3.0` | 公式 D：晴空萬里外推目標之 ATR 倍數，$\text{Spot} + 3.0 \times \text{ATR}_{1D}$ | `nexus_core/market_analysis/room_threshold.py` |
| `_BLUE_SKY_PROXIMITY_PCT` | `0.02` ($2\%$) | 公式 D：距 60 日高點此比例內即視為貼近前高，啟用擴展 | `nexus_core/market_analysis/room_threshold.py` |

**校準狀態**：`_ROOM_ATR_1D_MULTIPLIER`、`_BREAKDOWN_NEXT_STRIKE_ATR_1D_MULTIPLIER` 已登錄為可校準參數，由離線事件研究以純價格代理產出建議（GEX 牆體以前 10／60 日高低點代理，證據力有限）；`_ROOM_ABSOLUTE_FLOOR_PCT` 屬風險政策，只報告不提案。GEX 相關門檻的正式調整須等待前向蒐集資料，見 [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md)。

---

## 5. 邊界條件、風控熔斷與例外處理

1. **降級階梯與強制揭露**：任一輸入缺失，該項即自 $\max()$ 中剔除，其餘項與 $3.5\%$ 絕對底線照常參與；三項皆不可得時門檻即為 $3.5\%$。任何降級都會標記 `is_degraded` 並附上可直接呈現的繁體中文原因字串，呼叫端**有義務**向使用者揭露——左側／做空六重鐵律的逐項判定字串以 `｜⚠️` 前綴附加。`/x` 分析中心的 GEX 欄位自 2026-11 起不再使用公式 A／B，故無此揭露義務。

2. **`0.01` 佔位值陷阱**：`EnhancedWatchlistMetrics.atr_14` 的欄位約束是 `gt=0.0`，因此「日線 ATR 取不到」時寫入的是 `0.01` 佔位值而非 `0`。判定有效性時必須排除此值，否則會得到一個約 $0.015$ 美元的假緩衝。`resolve_atr_15m()` 內建此排除。

3. **NaN / Inf 輸入**：所有輸入一律經 `math.isfinite()` 與正值檢查，不合格者視為缺失並走降級路徑，絕不拋例外——所有呼叫端都是盤中熱路徑。

4. **停損墊片與軌道一的強制同步不變式**：公式 A/B 的 $0.5$ 必須恆等於 `anti_washout.py` 軌道一的 `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT`。早期版本依文獻規格使用 $1.5$，與引擎實際執行的 $0.5$ 脫鉤，使 $\text{Risk}_{\text{actual}}$ 系統性高估真實風險（252 點參數掃描顯示該分歧單獨造成「應保留進場格點」的保留率自 $100\%$ 掉到 $92.5\%$），且讓 $2.2:1$ 退化成無法驗證的保守下界。另有一條連帶不變式：`_BUFFER_LOWER_MULTIPLIERS["LEFT"]` 必須 $\le$ 本墊片倍數——貼牆進場時停損距離恆等於墊片倍數 $\times \text{ATR}_{15m}$，下界一旦高於它，左側策略的設計中心點本身就永遠無法通過。兩條不變式皆有單元測試鎖定。

5. **統一量停損距離的必要性**：三種剖面全部量停損距離（見 §2.2），不再有「量牆距 vs 量停損距離」的分歧。若退回牆距量測，左側六重鐵律的條件二將近乎永遠無法通過——左側條件二本來就要求現價密著 Put Wall，牆距在設計上趨近於零。修改量測基準前必須先確認左側密著帶定義未一併調整。

6. **`stop_wall` 的現價物理約束前置義務**：傳入公式 A 的 `stop_wall` 必須是**已通過現價物理約束校驗**的牆體。`compute_reference_stop()` 對「牆體落在現價錯誤一側」有一道拓撲逆轉 fallback（LONG 改用 $\text{Spot} - 2.0 \times \text{ATR}_{15m}$），它保證停損不會落在進場價的錯誤一側，但代價是 $\text{Risk}_{\text{actual}}$ 退化成一個**與真實支撐位置完全脫鉤的固定 ATR 代理**。快取牆體已失效（現價跌穿 Put Wall）而次一道真實支撐遠在下方時，門檻會被系統性低估——現價 $\$100$／失效底牆 $\$102$／真實支撐 $\$90$／$\text{ATR}_{15m} = 1.0$ 的數值範例是門檻 $4.4\%$ vs $23.1\%$。因此呼叫端**有義務**先經 `resolve_room_threshold_inputs(target_spot=...)` 重錨（規則見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §2.2.2），重錨不到則傳 $0.0$ 讓 $\text{Risk}$ 項走降級剔除而非假值。

7. **降級揭露不得因判定有利而省略**：`is_degraded` 的揭露義務與判定結果無關。空間充足、緩衝落在甜蜜點等**有利**結論若建立在降級門檻上，同樣必須輸出 `degrade_reason`——否則使用者會誤以為那是完整數據下的判定。（`/x` GEX 欄位已不呈現公式 A／B 判定，此義務僅適用於仍使用它們的呼叫端。）

8. **`/x` GEX 區塊不發進場判定（2026-11 起，隨右側規則退役；2026-12 版面已改為單一熱力圖，見本條末尾修訂註記）**：🛡️ 下檔支撐／🚧 上檔壓力只列市場結構事實——距現價空間、牆位深度、助跌區／紙牆標籤、結構失效線——不再印任何進場可否、停損距離合格與否、盈虧比之類的判定字樣，也不再呼叫公式 A／B。多頭進場判定只在同一 embed 的 Target Lock 擠壓區塊（見 [`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md) §5.x）。保留的呈現規則：
    - **（2026-12 修訂）釘住目標改為 Pin Magnet，不再等於 CallWall**：舊規則在「全鏈 Long Gamma 且 $0 \le$ 上檔空間 $\le 1 \times \text{ATR}_{1D}/\text{Spot}$」時把 CallWall 當釘住履約價，ATR₁D 不可得時退回現價 $1\%$ 帶（`_PIN_FALLBACK_BAND_PCT`），該規則已移除。釘住目標改由 `gex_pin_structure.find_pin_magnet(profile, spot, atr_1d)` 決定：$[\text{Spot} - \text{ATR}_{1D},\ \text{Spot} + \text{ATR}_{1D}]$ 內**淨 GEX 為正且最大**的履約價（同值取離現價較近者），與 CallWall 是否貼近無關。ATR₁D 無效或帶內沒有正 GEX 時回 `None`（無推薦）：📌 體制結論句不印「釘住」，ℹ️ 折疊列標 `釘住目標 (ATR₁D 缺)`／`釘住目標 (±1×ATR₁D 內無正 GEX)`，**不退回 $1\%$ 帶或任何預設履約價**。完整規則見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 8 點。CallWall 仍只作為「上檔壓制」與擠壓封頂的參考。
    - **CallWall 貼牆帶**（「空間行尾加📌 貼牆」文案為 2026-12 前呈現；現行熱力圖 CallWall 列標 `貼牆壓制`、擠壓判定行尾標 `⚠封頂`，帶寬公式不變，ATR₁₅ₘ 缺值時由日線 ATR 折算）：距 CallWall $< \max(\text{ATR}_{15m}/\text{Spot},\ 0.10\%)$（常數 `_CALLWALL_HUG_MIN_PCT = 0.10`，PRE_CALIBRATION／僅呈現）時，空間行尾加「📌 貼牆(<帶寬%)」；此規則仍供 Target Lock 的 ⚠封頂判定使用。
    - PutWall 為助跌區／紙牆時，停損行改為「參考失效線（淨 GEX 支撐 − 0.5×ATR₁₅ₘ）」為主行、「PutWall 失效線」為次行（見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 7 點）；PutWall 行已帶〔助跌區／紙牆〕標籤，不再另加閘門說明。
    - 以上皆為呈現層；左側／做空引擎閘門與公式 A／B 的消費端不變。
    - **（2026-12 版面修訂）**：`/x` 的 🛡️ 下檔支撐／🚧 上檔壓力樹狀區塊與「⚙️ 體制判讀」區塊已刪除，改為 `🧲 GEX 結構與體制` 單一欄位：6–8 列熱力圖（`_x_gex_render.render_gex_rows`）加一行 `📌 體制結論`（`render_regime_conclusion`）。失效線／加速線改由 `gex_pin_structure.level_line()` 依**該履約價自己的 GEX** 判斷（見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 8 點），不再以面板總淨 GEX 一概而論；上述「參考失效線為主行、PutWall 失效線為次行」的雙行呈現隨之由單線取代，助跌區／紙牆僅保留為 PutWall 列的行內標籤。「結算價操作指引」段落同時移除，改為 📌 句尾的結算日引力／重心轉移短註（見 [`../valuation_pricing/02_expected_move_and_max_pain.md`](../valuation_pricing/02_expected_move_and_max_pain.md) §5.7）。

9. **ATR₁D 取數的網路成本**：`fetch_atr_1d()` 刻意**不**使用 `force_refresh`——日線 ATR 的量級在盤中幾乎不動，既有的日線快取足以覆蓋整個交易日。呼叫端應優先沿用手上已有的 `atr_14`（radar 快取、`EnhancedWatchlistMetrics` 皆已攜帶），只有真的取不到才發動抓取。

10. **日線噪音帶參考停損（並列、待校準）**：`/x` 在結構失效線行尾並列「｜日線參考 $x (↓y%)」，即 $\text{PutWall} - 0.25 \times \text{ATR}_{1D}$（倍數為 `room_threshold._DAILY_NOISE_STOP_ATR_1D_MULT`，/x 與 calibration 共用）。ATR₁D 先取 `atr_1d`、再取 `atr_14`，並以 `is_valid_daily_atr()` 排除 $0.01$ 佔位值（與 §5 第 2 點同一判定）；PutWall 不低於現價、停損不低於現價、PutWall 異常降級分支、淨 GEX 助跌區或紙牆分支（PutWall 已被宣告不可靠）皆不輸出。**（2026-12 修訂）** 新版熱力圖不再並列「日線參考」：PutWall 淨 GEX 為負且距現價 $> 3\%$（`PUTWALL_ACCEL_MIN_DIST_PCT`，PRE_CALIBRATION／僅呈現）時，PutWall 列改印同公式的「加速線」$\text{PutWall} - 0.25 \times \text{ATR}_{1D}$（`putwall_acceleration_line()`，沿用同一常數 `_DAILY_NOISE_STOP_ATR_1D_MULT`）；淨 GEX 為正的支撐則印失效線 $K - 0.5 \times \text{ATR}_{15m}$（見 microstructure/02 §5 第 8 點）。這只是並列參考，不改任何閘門；校準比較見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13 的「停損墊片比較」，樣本不足前維持現行 $0.5 \times \text{ATR}_{15m}$。

11. **公式 D 的 fail-open 例外**：本規格書其餘所有降級皆遵循「資料缺失即保守」，唯獨公式 D 的 $\text{High}_{60d}$ 缺失時刻意**fail-open**（見 §2.5 降級規則）——這是唯一的例外，因為此處要保護的風險是「誤判創新高標的為封頂、白白錯過趨勢」，與其餘公式要保護的「誤判空間充足、實際冒了過大風險」方向相反。新增公式 D 的消費端時不得將此例外誤用於其他降級路徑。

12. **公式 D 消費端須取得完全相同的天花板值**：`regime_classifier.py`（Regime IV 封頂判定）、`advisory_mode.py` 與 `intraday_pipeline/entry_advisor.py::_compute_long_levels`（左側價位）各自獨立呼叫 `fetch_high_60d()` 與 `fetch_atr_1d()`，而非共用同一次快取結果——與既有 $\text{ATR}_{1D}$ 三處各自抓取的既有模式一致（見 §2.1 的 `resolve_room_threshold_inputs()` 匯聚點僅服務左側／做空兩套鐵律與 `entry_advisor`，`regime_classifier.py` 本身並未走該匯聚點）。三者理論上應取得相同快取值，但因各自的抓取時序不同，實務上不保證同一輪次三者快取命中同一份快照；這是既有架構的已知限制，非公式 D 新引入。

13. **Kelly 呈現與賣方前提（2026-10-08 起；2026-12 起改為收合／展開，見 [`../risk_portfolio/02_vix_battle_ladder_and_kelly.md`](../risk_portfolio/02_vix_battle_ladder_and_kelly.md) §5.8）**：`/x` 的 Kelly 區塊標題為「賣 Put 曝險上限 (Kelly·16Δ，非現貨進場許可)」，「每口」註明未指定到期日；它是賣出 16Δ Put 的額度，與現貨進場閘門（上檔空間、停損距離、盈虧比）不同源，閘門全紅時仍可能有口數。（以下標題判決、「建議上限」行與「系統風控」呈現為 2026-12 前版面，現行格式見 risk_portfolio/02 §5.8）為免口數被讀成許可，標題依賣方前提下判決：任一項 ❌ 標題改為「賣 Put 曝險上限 (Kelly·16Δ) ⛔前提未過」；無 ❌ 但有 ⚠ 為「… ⚠前提待確認」；全過維持原標題。口數 > 0 且現價有效時，「建議上限」行改顯示被指派名目（口數 × 現價 × 100，緊湊格式如 `$327K`、`$1.2M`、`$8,400`）與 β 加權 Delta 佔資金比；0 口維持原文。高波提示（IVR > 50 或跨式 IV > 80%）在 14 日內有財報時，建議改為「財報跳空風險，縮小部位勿賣方收租」，不再建議賣方策略（STO 禁用文案不變）。口數的計算規則（擔保上限、β 對沖折抵、IVR 未知減半等）見 risk_portfolio/02，另自 2026-12 起，`/x` 的 `🚦 判定` 阻擋時，展開的賣 Put 主行改為「⏸ 上限 n 口（全局判定：觀察名單｜…）」而非「✅」，口數與子行不變；現貨擠壓 `ENTRY` 主行同樣改為「⏸ 進場訊號 … 部位上限 …（全局判定：觀察名單）」（見 strategies/10 §5.x）。本節只在呈現層補一行「賣方前提」：`IVR`（未知或異常值⚠、`is_selling_locked_by_ivr()` 鎖定 ❌，門檻不另寫死）、`結算窗`（原名「引力」，易與 Max Pain 磁吸混淆；沿用結算指引已算的 `find_settlement_gravity()` 結果，有值 ❌；✅ = 不在 DTE≤1 結算窗口，不代表 Max Pain 磁吸成立；斷路器觸發時 `—`；2026-12 起 `/x` 一律印 `—（未指定到期）`，因 Kelly 無指定到期日）、`牆淨GEX`（PutWall 淨 GEX < 0 ❌）、`局部Γ`（局部體制為 SHORT_GAMMA ❌）、`事件`（沿用 IV 區塊的財報／總經事件加載判定 ⚠）；GEX 缺失的兩項顯示 `—`。無風控警示時省略「系統風控」整行。Kelly 為 0 口且無禁用／暫停警示時，「0 口原因」改顯示數字（見 risk_portfolio/02 §5.x）：單口 IV 調整後 SPY 等值股數 > 可用額度股數，或組合既有 Delta 已用盡額度；欄位缺失時沿用舊文案。

14. **`/x` GEX 欄位的過期與缺失揭露（僅呈現）**：GEX 欄位不得把缺失或過期資料呈現為即時資料。(a) 降級快取（`_is_stale_cache`）時，`/x` 標題（`🌌 標的分析中心`）標示 `GEX 舊快照 Nm`（以快照 `_data_ts`（epoch 秒）計算，年齡不足 1 小時）或 `GEX 舊快照 Nh`（最小為 1）；缺 `_data_ts` 時標示 `GEX 舊快照`。非降級快取時，RTH 鎖定快照（`_rth_locked` 且有 `_data_ts`）改標示 `RTH 快照 HH:MM`（美東）；此標示與 `GEX 舊快照` 互斥，降級快取優先。(b) 同時比較快照 `spot` 與即時價 `c_val`，兩者皆 $>0$ 且偏離 $\ge 1\%$ 時，欄內首行下方加一行「⏱ 快照現價 $x → 即時 $y（±z%）」；偏離超過 $1 \times \text{ATR}_{1D}/\text{Spot}$（ATR 先 `atr_1d` 後 `atr_14`，以 `is_valid_daily_atr()` 驗證，皆無效退回 $5\%$）再加「，牆位僅供參考」。(c) 完全沒有可用 GEX 輪廓時不再靜默略過，改輸出欄位「GEX 資料暫缺（期權鏈未刷新且無可用快照）」。現價附近 7 檔履約價的曝險皆為 0 且有靜態 PutWall 時，盤中顯示 `⚠️ GEX 鏈暫無有效曝險｜靜態 PutWall $x（沿用舊底牆）`，非盤中顯示 `⚠️ GEX 鏈盤前未刷新｜靜態 PutWall $x（快取底牆）`。（2026-12 修訂：(a) 的欄名後綴已移除，改在 `/x` 標題標 `GEX 舊快照 Nm`／`GEX 舊快照 Nh`／`GEX 舊快照`；(c) 改為 `🧲` 欄內的「GEX 資料暫缺」一行；(d) 的日線參考停損已不再輸出。(b) 的 ⏱ 漂移行保留。）以上皆為字串，不改任何閘門、門檻或 Kelly 輸入；新鮮 GEX 路徑不新增任何文字（守住 `/x` 字數預算）。(d) 另，日線參考停損於 PutWall 為助跌區／紙牆時一律不輸出（即使現價下方無淨 GEX 支撐，見第 10 點）。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/room_threshold.py`：
  - 公式 A：`compute_dynamic_room_threshold()`
  - 公式 B：`evaluate_wall_buffer()`、下界倍率表 `_BUFFER_LOWER_MULTIPLIERS`、絕對上界 `_BUFFER_MAX_STOP_DISTANCE_PCT`
  - 公式 C：`evaluate_next_strike_space()`
  - 公式 D：`resolve_effective_target()`、`EffectiveTarget`（見 §2.5）
  - 量綱折算：`resolve_atr_15m()`
  - 停損推導：`compute_reference_stop()`（公開，SHORT_ENTRY 倉位計算共用；保留私有別名 `_compute_reference_stop`）
- `nexus_core/market_analysis/atr_utils.py`：`fetch_atr_1d()`、`fetch_atr_15m()`、`compute_atr_15m_from_df()`、`compute_atr_14_from_daily_df()`、`fetch_high_60d()`、`compute_high_60d_from_daily_df()`（公式 D 的 60 日高點資料源，`shift(1)` 防前視）
- `nexus_core/market_analysis/dynamic_rollover/_shared.py`：`resolve_room_threshold_inputs()`（三項輸入的集中解析、取數優先序，以及 `target_spot` 的 Put Wall 現價物理約束校驗）
- `nexus_core/market_analysis/dynamic_rollover/opportunity_cost.py`：僅剩共用條件五（左側／做空／擠壓共用的財報與大盤 Regime 閘門）與 EV 代理目標挑選；右側條件二／條件三已隨右側鐵律退役，不再消費公式 A／B
- `nexus_core/market_analysis/dynamic_rollover/regime_classifier.py`：Regime IV 個股結構封頂分支呼叫公式 D 取代裸 Call Wall 判定空間是否不足（見 §2.5）
- `nexus_core/market_analysis/dynamic_rollover/pyramid_add.py`：加碼條件改為擠壓規則判定，不再消費公式 A／B／D
- `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py`：`_compute_long_levels`（左側價位）使用 `compute_reference_stop()` 與公式 D；做空價位走 `short_entry_sizing.py`
- `nexus_core/market_analysis/dynamic_rollover/left_side_entry.py`：左側條件二／條件三（**已**套用 `target_spot` 重錨，重錨值經 `stop_wall=` 餵入條件三；條件二刻意仍用 raw Put Wall——它量的是「距原始底牆多遠」的密著帶，餵重錨值會讓該語意失效）
- `nexus_core/market_analysis/dynamic_rollover/short_side_entry.py`：做空條件二／條件三（**刻意不**套用——做空的停損牆是現價上方的 Call Wall，由條件二的 `_scan_resistance_wall_above_spot()` 自行解析並以 `resistance_wall` 傳給條件三）
- `nexus_core/market_analysis/dynamic_rollover/regime_classifier.py`：Regime III / IV / V 的空間與緩衝判定
- `nexus_core/tests/unit/test_room_threshold.py`：三組公式與降級階梯的單元測試
- `nexus_core/tests/unit/test_blue_sky_ceiling.py`：公式 D 的降級路徑、貼近前高判定、fail-open 例外與一致性測試
