# 6-Regime 市場環境動態路由矩陣技術規格書

## 1. 核心哲學與適用市場環境

在多變的美股量化交易實務中，單一指標或固定偏向的操盤模型（例如純順勢突破或純逆勢抄底）在市場結構轉換時往往遭受重大虧損。當市場處於強趨勢時，逆勢接刀將面臨連續追殺；而在區間震盪或流動性陷阱中，追漲買突破則容易落入做市商假突破洗盤。更危險的是，當系統性流動性危機爆發或上方存在龐大期權實體封頂時，任何未經環境過濾的多頭進場皆屬致命風險。

> 2026-10 起，`DYNAMIC` 模式下除了 Regime I（左側）與 Regime V（做空）以外的所有 Regime（III、III-B、II、IV），多頭建倉一律交給 [`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md) 的擠壓規則判定；宏觀鎖定改由擠壓路徑的否決條件獨立判定，個股 Call Wall 封頂改由擠壓路徑的壓力區閘門處理。下文描述的 III／III-B 路由至右側六重鐵律，僅為歷史設計；分類器本身與前向紀錄仍保留。

Nexus Seeker 的核心架構導入了 **6-Regime 市場結構動態路由矩陣**（`DynamicRegime`），將市場行情精確劃分為六種微觀拓撲狀態（依判定優先序列出）：
1. **Regime IV 宏觀鎖定分支（最高優先級，壓過一切）**：當大盤爆發系統性流動性危機（`SYSTEMIC_LIQUIDITY_CRISIS`）、做市商集體翻入負 Gamma 順向踩踏（`SHORT_GAMMA_CRITICAL`）、或 VIX 期限結構深度倒掛（Front-month 溢價超過 10%）時觸發。此狀態下系統硬性凍結**一切方向**的新開倉——包含做空：系統性流動性危機下空頭同樣會被劇烈軋空，不是安全的方向。此分支刻意在 15m K 線與 ATR 抓取**之前**判定，能早退就不為它多發一次網路請求。在組合避險層級（見 [`04_dynamic_rollover_state_machine.md`](04_dynamic_rollover_state_machine.md) §2.12）：當大盤僅處於**淺負 Gamma 區**（`SPX`／`SPY` 代理低於 `Gamma Flip` 介於 $0\%$ 至 $-1.0\%$ 含）時，嚴禁動用 `-3x` 反向 ETF，避險僅限「直接現股減碼 $\to$ `BOXX`」，至多允許 $-1\times$ `PSQ`（或 `SH`）；唯有當大盤確認進入**明顯深跌破位三重硬鎖**（`SPX`／`SPY` 代理跌破 `Gamma Flip` 嚴格 $> 1.0\%$ 且 $\text{VIX} \ge 22.0$ 且 $\text{VTS} > 1.00$）時，始得針對 $\ge 100$ 股核心持倉評估 `-3x` 避險（仍先評估直接減碼 $\to$ `BOXX` 或單腿個股 Protective Put）。
2. **Regime V（破位追空態）**：標的現價同時跌破 Gamma Flip、Session VWAP 與 Put Wall，做市商翻入負 Gamma 並對下跌順勢助跌；上方阻力頂牆完好且牆距落在緩衝雙邊界內；下方至次級負 Gamma 節點尚有 $\ge 2.0 \times \text{ATR}_{1D}$ 的空間；伴隨 15 分鐘實體陰線與 1.5 倍放量，RSI 位於弱勢空頭區間（$< 45$）。此狀態路由至「做空破位追空六重鐵律」；通過後產生**獨立的 `SHORT_ENTRY` 做空進場訊號**（見 [`07_short_side_breakdown_ironclad.md`](07_short_side_breakdown_ironclad.md)），絕不進入機會成本轉倉或核心資金部署的多頭下游。由於 Regime V 要求跌破 Put Wall，`DYNAMIC` 模式只會產生「破位追空」子模式。
3. **Regime I（左側接刀態，極端負乖離吸籌）**：標的價格短線遭遇非理性恐慌拋售，現價嚴重偏離當日均價達 $1.5 \times \text{ATR}_{15m}$ 以上，15 分鐘 RSI 進入極度超賣區（$\le 30$），但下方精準密著做市商 Put Wall 底牆（$-1.0\% \sim +1.5\%$ 容差帶）。此狀態下預期做市商被動買盤將提供強力緩衝，路由至「左側均值回歸六重鐵律」——注意左側**仍是做多**。 **判定優先序為條件式優先於 Regime IV 個股結構封頂**：左側進場閘門條件三只量測至 $\min(\text{VWAP},\ \text{Gamma Flip})$ 的回歸空間、不檢查 Call Wall／STO Call 封頂，故僅當所有適用封頂位階（有效目標、STO 封頂履約價）皆**高於**該回歸目標時，Regime I 才優先於個股結構封頂（封頂不阻擋回歸路徑，理由字串附註）；封頂位階 $\le$ 回歸目標或回歸目標無法計算時，仍由 Regime IV 優先；無封頂時 Regime I 行為不變。
4. **Regime IV 個股結構封頂分支**：上方阻力牆空間低於動態自適應波動率門檻、或偵測到機構級單筆大額 STO Call 巨鯨物理封頂。此分支**排在 Regime V 與（條件式）Regime I 之後**——Regime I 僅在封頂位階皆高於回歸目標時才勝出，見上方第 3 項；排在 Regime V 之後是刻意設計——壓頂與破位可以同時成立，若不拆分優先序，做空將永遠被 Regime IV 遮蔽而無法觸發。
5. **Regime III（右側動能態，突破順勢）**：標的現價確認站穩做市商自穩定分界線（Gamma Flip）與當日成交量加權均價（Session VWAP），且上方具備充裕獲利空間（Call Wall 空間 $\ge$ 動態門檻），下方有有效正 Gamma 支撐牆貼身防禦（牆距落在緩衝雙邊界內），同時伴隨 15 分鐘實體陽線與 1.5 倍放量突破，RSI 位於強勢多頭區間（$> 55$）。此狀態路由至「右側動能六重鐵律」。
6. **Regime III-B（右側趨勢延續態，續航順勢）**：標的**已在**趨勢之中、而非正處於突破瞬間。最近 6 根已收盤 15 分鐘 K 棒中至少 5 根收盤同時站穩 Gamma Flip 與 Session VWAP，做市商仍處正 Gamma（Net GEX $> 0$），15 分鐘 RSI 落在 $50 < \text{RSI} < 78$，上方空間與下方底牆的要求與 Regime III 完全相同。此狀態同樣路由至「右側動能六重鐵律」，但條件一改判「持續站穩」、條件四的主力 UOA 改為 5 個交易日回看窗（見 [`02_right_side_momentum_ironclad.md`](02_right_side_momentum_ironclad.md) §2.1.1／§2.4.1）。

   **為什麼需要獨立一態**：Regime III 的放量突破與實體陽線是「特定瞬間」才會出現的事件特徵，而趨勢的續航段是縮量、陰陽交錯的——錯過啟動那一根，整波行情就再也沒有進場路徑。這是系統長期「操作次數過少、錯過上漲趨勢」的直接成因。III-B 只放寬**進場節奏**的兩項判準，條件二（底牆緩衝雙邊界）、條件三（非對稱空間與物理封頂）、條件五（財報／總經安全閥）、條件六（0/1 DTE 雜訊）四項**風控**逐字不動。

   **判定優先序必須排在 Regime III 之後**：突破當下兩者的條件都會成立，此時應歸類為 Regime III——它帶著更強的進場證據（放量 + 實體陽線），且 III-B 的 UOA 時間窗放寬不應套用在突破態上（突破那一瞬間機構掃單與價格同步發生，要求主力同時表態是合理的）。
7. **Regime II（混沌泥淖態，全系統休眠）**：兜底分支。當標的處於無人區過渡震盪，既未展現右側突破動能、亦未維持趨勢延續結構、未到達極端左側做市商底牆、也未構成結構性破位，或任何關鍵量化數據（現價、GEX Profile、15m K 線）缺失時，系統啟用 Fail-Safe 機制，自動休眠觀望，嚴禁盲目交易。

### 資料快照複用設計 (RegimeMarketData Snapshot)
傳統量化架構中，「盤勢分類器」與「進場鐵律檢核」往往各自獨立請求市場數據（如 15m K 線、Session VWAP、ATR）。這不僅造成重複的網路 I/O 延遲，更會因為毫秒級的時間差取得不同的數據快照，引發「分類器判定為 Regime I，但進場檢核時 K 線更新導致條件失效」的邏輯分歧。Nexus Seeker 設計了 `RegimeMarketData` 命名元組，將分類過程中實際取得與計算的數據快照原樣傳遞至後續進場確認管線，確保系統決策建立在不可變的同一時空切片之上。

---

## 2. 數學模型與量化推導

### 2.1 VIX 期限結構倒掛率 (VTS Ratio)
VIX 期限結構是衡量全市場流動性緊縮與恐慌程度的領先指標：
$$
\text{VTS Ratio} = \frac{\text{VIX}}{\text{VIX3M}}
$$
- 當 $\text{VTS Ratio} \ge \text{\_REGIME\_IV\_VTS\_BACKWARDATION\_RATIO} = 1.10$ 時，代表即期市場避險情緒較 3 個月期出現超過 10% 的極端倒掛溢價，標誌著短期流動性極度匱乏與市場結構性斷裂，強制觸發 Regime IV。

### 2.2 帶正負號的阻力牆空間率 (Call Wall Proximity Pct)
阻力空間判定摒棄「Call Wall 必然在現價上方」的假設，採用帶正負號的相對距離公式：
$$
\Delta_{\text{CallWall}} = \frac{\text{CallWall} - \text{Spot}}{\text{Spot}}
$$
比較基準自固定 $5\%$ 升級為**動態自適應波動率門檻**（完整推導見 [`06_dynamic_adaptive_room_threshold.md`](06_dynamic_adaptive_room_threshold.md) 公式 A）：

$$
\text{Threshold}_{\text{dynamic}} = \max\Big(2.2 \times \text{Risk}_{\text{actual}},\ 1.5 \times \frac{\text{ATR}_{1D}}{\text{Spot}},\ 0.035\Big)
$$

- 若 $\Delta_{\text{CallWall}} < \text{Threshold}_{\text{dynamic}}$（含現價已穿過／跌破 Call Wall 導致值為負數的情形），代表上方壓制極近，不具備多頭獲利盈虧比，觸發 Regime IV 個股結構封頂分支。
- 若 $\Delta_{\text{CallWall}} \ge \text{Threshold}_{\text{dynamic}}$，則滿足 Regime III 右側動能的阻力空間要求。
- 路由層（本分類器）與左側／做空進場閘門（進場確認層）共用同一條公式（現行右側路徑已改走擠壓規則，不再使用六重鐵律條件三），但仍**各自獨立呼叫、各自持有輸入**——`constants.py` 明訂的「兩層門檻不合併」政策針對的是可變旋鈕，不是演算法。

### 2.3 做市商正 Gamma 支撐牆即時防禦距離
支撐位在物理定義上必須位於現價下方，有效防禦距離計算如下：
$$
d_{\text{Support}} = \frac{\text{Spot} - \text{SupportWall}}{\text{Spot}}
$$
約束條件自固定上限 $5\%$ 升級為**停損距離雙邊界**（公式 B，`profile="RIGHT"`）：

$$
2.5 \times \frac{\text{ATR}_{15m}}{\text{Spot}} \le \frac{\text{Spot} - (\text{SupportWall} - 0.5 \times \text{ATR}_{15m})}{\text{Spot}} \le 0.08
$$

- **下界**防「停損落在日內雜訊帶內」而遭做市商 Liquidity Sweep 洗出場。舊版的 $0 < d_{\text{Support}}$ 只要求牆在下方，對此完全無防護。
- **上界為絕對 $8\%$**的風險兜底。刻意不用 ATR 縮放——那會與 Call Wall 空間門檻的 $2.2 \times \text{Risk}$ 重複定價同一風險，且低波標的的可接受帶會窄於一個履約價間距。
- $\text{ATR}_{15m}$ 不可得時自動退回舊版的 $0 < d_{\text{Support}} \le 5\%$ 單邊牆距判定。

### 2.4 15 分鐘放量突破倍數
回看基準採用排除未成型當前根的前 20 根 15 分鐘已收盤 K 棒平均成交量：
$$
\overline{\text{Volume}}_{20} = \frac{1}{20} \sum_{i=1}^{20} \text{Volume}_{t-i}
$$
$$
\text{Surge Ratio} = \frac{\text{Volume}_{t}}{\overline{\text{Volume}}_{20}} \ge \text{\_REGIME\_III\_VOLUME\_SURGE\_MULT} = 1.5
$$
配合實體陽線條件：$\text{Close}_t > \text{Open}_t$。

### 2.5 趨勢延續的持續站穩結構（Regime III-B）

Regime III 量的是**單一根** K 棒的事件強度；Regime III-B 量的是**一段窗口**的結構維持率。設最近 $N$ 根已收盤 15 分鐘 K 棒為 $\{B_{t-N+1}, \dots, B_t\}$，結構門檻取兩條分界線的較高者：

$$
L = \max\big(\text{GammaFlip},\ \text{SessionVWAP}\big)
$$

$$
H = \sum_{i=t-N+1}^{t} \mathbb{1}\big[\text{Close}_i > L\big]
\;\ge\; \text{\_REGIME\_III\_B\_MIN\_HELD\_BARS} = 5
$$

其中 $N = \text{\_REGIME\_III\_B\_LOOKBACK\_BARS} = 6$（即 1.5 小時窗）。

**$5/6$ 容差是本路徑的關鍵設計**：趨勢中允許出現 1 根跌破 VWAP 的洗盤針。若要求 $6/6$，判定將退化回「特定瞬間皆須成立」的事件式語意，與 Regime III 無異，本路徑即失去存在意義。

動能區間採雙邊界，與 Regime III 的單邊下限不同：

$$
\text{\_REGIME\_III\_B\_RSI\_MIN} = 50 < \text{RSI}_{15m} < \text{\_REGIME\_III\_B\_RSI\_MAX} = 78
$$

下限 $50$ 為多空軸；上限 $78$ 刻意低於傳統超買線 $80$，留一段緩衝——趨勢延續路徑最危險的失效模式正是「在超買頂部追高」，Regime III 有放量突破作為事件證據可以承擔這個風險，III-B 沒有。

另要求做市商仍處正 Gamma 自穩定區：

$$
\text{NetGEX} > 0
$$

$\text{NetGEX}$ 優先取上游算好的純量，缺失時自 GEX Profile 逐檔加總；兩者皆不可得時判定為 $\text{NaN}$ 並 fail-safe 不成立——**絕不以 $0.0$ 冒充「已知為非負」**。

### 2.6 左側極端負乖離與 Put Wall 密著帶
左側接刀要求現價向下深度偏離 Session VWAP 超過 1.5 倍的 15 分鐘 ATR：
$$
\text{Spot} \le \text{SessionVWAP} - \text{\_REGIME\_I\_VWAP\_ATR\_MULT} \times \text{ATR}_{15m}
$$
其中，做市商 Put Wall 密著容差帶定義為：
$$
d_{\text{Put}} = \frac{\text{Spot} - \text{PutWall}}{\text{Spot}} \in [-0.010, \; +0.015]
$$
即現價允許在 Put Wall 下方 1.0%（微幅跌破洗盤）至上方 1.5% 的極窄區間內。同時疊加 RSI 極端超賣：$\text{RSI}_{14} \le \text{\_REGIME\_I\_RSI\_MAX} = 30.0$。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([開始: 標的動態市場結構分類]) --> CheckData{"資料有效性檢查<br/>Spot > 0 且 GEX 有效?"}
    CheckData -- 否 --> ReturnRegimeII["返回 Regime II: 混沌泥淖態<br/>Fail-Safe 休眠觀望"]
    CheckData -- 是 --> CheckMacro{"Regime IV 宏觀鎖定審查<br/>(在 15m/ATR 抓取之前，可早退)"}

    CheckMacro -- 大盤 SHORT_GAMMA 或 LIQUIDITY_CRISIS --> ReturnRegimeIV["返回 Regime IV: 結構封頂/危機態<br/>全面鎖定 / 嚴禁任何方向進場"]
    CheckMacro -- VTS Ratio >= 1.10 --> ReturnRegimeIV

    CheckMacro -- 全數否 --> Fetch["抓取 15m K 線 + 計算 ATR_15m / ATR_1D<br/>(動態門檻所需)"]
    Fetch --> CheckCap["計算個股結構封頂旗標<br/>Call Wall 空間 < 動態門檻?<br/>或 STO Call 巨鯨物理封頂?"]
    CheckCap --> CheckBars{"15m K 線檢查<br/>已收盤 K 棒 >= 21 根?"}

    CheckBars -- "否，且已結構封頂" --> ReturnRegimeIV
    CheckBars -- "否，且未結構封頂" --> ReturnRegimeII
    CheckBars -- 是 --> CheckRegimeV{"Regime V 破位追空審查<br/>全部條件是否成立?"}

    CheckRegimeV -- "Spot < GammaFlip 且 Spot < VWAP 且 Spot < PutWall<br/>次級負 GEX 節點空間 >= 2.0 x ATR_1D<br/>上方頂牆停損距離落在 [2.5 x ATR_15m, 絕對 8%]<br/>15m 實體陰線且放量 >= 1.5x<br/>15m RSI < 45" --> ReturnRegimeV["返回 Regime V: 破位追空態<br/>路由至: 做空破位追空六重鐵律"]

    CheckRegimeV -- 否 --> CheckRegimeI{"Regime I 逆勢接刀審查（先於個股封頂）<br/>全部條件是否成立?"}

    CheckRegimeI -- "Spot <= VWAP - 1.5 * ATR_15m<br/>15m RSI <= 30<br/>Put Wall 密著帶 [-1.0%, +1.5%]<br/>且（無個股封頂，或所有封頂位階 > min(VWAP, GammaFlip)）" --> ReturnRegimeI["返回 Regime I: 左側接刀態<br/>路由至: 左側均值回歸六重鐵律 (做多)"]

    CheckRegimeI -- 否 --> CheckCapGate{"個股結構封頂旗標成立?<br/>(含 Regime I 條件成立但封頂 <= 回歸目標)"}
    CheckCapGate -- 是 --> ReturnRegimeIV
    CheckCapGate -- 否 --> CheckRegimeIII{"Regime III 順勢突破審查<br/>全部條件是否成立?"}

    CheckRegimeIII -- "Spot > GammaFlip 且 Spot > VWAP<br/>Call Wall 空間 >= 動態門檻<br/>支撐牆停損距離落在 [2.5 x ATR_15m, 絕對 8%]<br/>15m 實體陽線且放量 >= 1.5x<br/>15m RSI > 55" --> ReturnRegimeIII["返回 Regime III: 右側動能態<br/>路由至: 多時間框架擠壓規則 (docs/strategies/10)"]

    CheckRegimeIII -- 否 --> CheckRegimeIIIB{"Regime III-B 趨勢延續審查<br/>(必須排在 Regime III 之後)"}

    CheckRegimeIIIB -- "近 6 根已收盤 K 棒至少 5 根<br/>收盤同時 > GammaFlip 且 > VWAP<br/>(須全屬同一交易時段)<br/>Net GEX > 0<br/>50 < 15m RSI < 78<br/>有效目標空間 >= 動態門檻<br/>支撐牆停損距離落在雙邊界內" --> ReturnRegimeIIIB["返回 Regime III-B: 右側趨勢延續態<br/>路由至: 多時間框架擠壓規則<br/>(分類條件為持續站穩、UOA 套 5 交易日回看窗)"]

    CheckRegimeIIIB -- 否 --> ReturnRegimeII
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_REGIME_IV_VTS_BACKWARDATION_RATIO` | `1.10` | Front-month VIX 溢價 3-month 超過 10% 視為流動性危機 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_ROOM_RISK_MULTIPLIER` / `_ROOM_ATR_1D_MULTIPLIER` / `_ROOM_ABSOLUTE_FLOOR_PCT` | `2.2` / `1.5` / `0.035` | 動態空間門檻三項；取代退役的 `_REGIME_IV_CALL_WALL_PROXIMITY_PCT` 固定 $5\%$ | `nexus_core/market_analysis/room_threshold.py` |
| `_ENTRY_UOA_CAP_RATIO_THRESHOLD` | `1.5` | STO Call 視為物理封頂的單筆 Volume/OI 門檻 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_BUFFER_LOWER_MULTIPLIERS["RIGHT"]` | `2.5` | 停損距離下界倍率；取代退役的 `_REGIME_III_SUPPORT_WALL_MAX_DIST_PCT` 固定 $5\%$ 上限 | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_MAX_STOP_DISTANCE_PCT` | `0.08` ($8\%$) | 停損距離的絕對上限兜底 | `nexus_core/market_analysis/room_threshold.py` |
| `_LEGACY_BUFFER_MAX_PCT` | `0.05` ($5\%$) | ATR 兩項皆缺時退回的舊版單邊上限（降級路徑） | `nexus_core/market_analysis/room_threshold.py` |
| `_REGIME_III_VOLUME_SURGE_MULT` | `1.5` | 15m K 棒成交量相對於過去 20 根均量的放大倍數 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_III_RSI_MIN` | `55.0` | 右側動能突破 15m RSI 最低多頭門檻 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_III_B_LOOKBACK_BARS` | `6` | Regime III-B「持續站穩」的回看已收盤 15m K 棒根數（1.5 小時窗） | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_III_B_MIN_HELD_BARS` | `5` | 上述窗口中至少須站穩的根數；$5/6$ 容差允許 1 根洗盤針 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_III_B_RSI_MIN` | `50.0` | 趨勢延續動能下限（多空軸） | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_III_B_RSI_MAX` | `78.0` | 趨勢延續動能上限，防在超買頂部追高；刻意低於傳統超買線 $80$ | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `REGIME_III_B_DRY_RUN` | `true`（預設） | III-B 確認出的指令只寫稽核軌跡、不推播 DM。翻轉判準已於 2026-11-27 退役（[`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.8 D）；現行沒有任何指令帶 III-B 標記，本旗標目前攔不到指令 | `nexus_core/config.py` |
| `_REGIME_I_VWAP_ATR_MULT` | `1.5` | 左側負乖離門檻：$\text{Spot} \le \text{VWAP} - 1.5 \times \text{ATR}_{15m}$ | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_I_RSI_MAX` | `30.0` | 左側接刀 15m RSI 最高超賣門檻 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_I_PUT_WALL_LOWER_PCT` | `-0.01` ($-1.0\%$) | 左側現價距 Put Wall 允許下穿洗盤之下界 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_I_PUT_WALL_UPPER_PCT` | `0.015` ($+1.5\%$) | 左側現價距 Put Wall 允許密著吸附之上界 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_ENTRY_VOLUME_LOOKBACK_BARS` | `20` | 成交量基準回看已收盤 15m K 棒根數 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_V_RSI_MAX` | `45.0` | 破位追空 15m RSI 最高空頭門檻（鏡像推導值，未經回測校準） | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_REGIME_V_VOLUME_SURGE_MULT` | `1.5` | Regime V 的 15m 放量倍數門檻 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_BREAKDOWN_NEXT_STRIKE_ATR_1D_MULTIPLIER` | `2.0` | Regime V 次級負 GEX 節點空間之最低倍數 | `nexus_core/market_analysis/room_threshold.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

1. **未成型 K 棒雜訊消除 (`trim_to_confirmed_15m_bars`)**：
   盤中當前最後一根 15 分鐘 K 棒仍在跳動，其成交量僅累積部分時間，若直接計算放量倍數會造成放量誤判，或在左側誤判為「縮量窒息」。分類器強制調用截斷函式，嚴格使用最近一根**已收盤**的完整 K 棒。若可用已收盤 K 棒不足 $20 + 1 = 21$ 根，一律回退至 Regime II。
2. **零除防護與負距離語意**：
   在計算 $\Delta_{\text{CallWall}}$ 與 $d_{\text{Support}}$ 時，皆先校驗 $\text{Spot} > 0$。若現價大於 Call Wall，$\Delta_{\text{CallWall}}$ 計算結果為負數，動態門檻必然大於它，直接覆蓋此情境判定空間不足（非誤判為已突破無限空間）。
3. **Regime III-B 的同一交易時段約束（fail-safe 不成立）**：
   `session_vwap` 來自 `fetch_session_vwap()`，是「當前（或最近一個已結束）交易時段」的**單一純量**。若回看窗跨越了前一交易日，等於拿昨天的收盤價去比今天的 VWAP——那不是「持續站穩」，只是兩個不相干數字的比較。因此窗口內 6 根 K 棒必須全屬同一交易日，否則直接判定 Regime III-B 不成立。
   實務效果是 III-B 最早於 **11:00 ET**（09:30 起第 6 根 15 分鐘 K 棒收盤）才可能觸發。這對一條「趨勢延續」路徑是合理的——開盤前 90 分鐘本來就還沒有「延續」可言，且可一併規避開盤競價的價格發現雜訊。
   ⚠️ 比較基準用的是「當下」的 Gamma Flip 與 Session VWAP 純量，而非每根 K 棒當時的值。Gamma Flip 是日內幾乎不動的結構位階，此近似可接受；VWAP 的近似則因同時段約束而被限制在 90 分鐘內，偏差有界。
4. **判定優先序不可任意調換**：Regime V 必須排在 Regime IV 的**個股結構封頂**分支之前，但排在**宏觀鎖定**分支之後。壓頂（Call Wall 空間不足）與破位（跌破 Put Wall）可以同時成立，若把個股結構封頂提前，做空將永遠被遮蔽而無法觸發；**Regime I 條件式排在個股結構封頂之前**（僅當所有封頂位階高於回歸目標 min(VWAP, Gamma Flip)，因左側閘門不檢查封頂），其餘情形 Regime IV 維持優先；反之宏觀鎖定必須壓過 Regime V——系統性流動性危機下做空同樣會被劇烈軋空。
   **Regime III-B 必須排在 Regime III 之後**：突破當下兩者的條件都會成立，若順序顛倒，帶著更強事件證據的突破態會被降級成放寬態，UOA 時間窗也會被錯誤地套用到突破進場上。III-B 同時排在 Regime IV 個股結構封頂之後——上方沒有空間時，趨勢再完好也不構成進場理由。
5. **動態門檻的降級是刻意的 fail-open**：15m K 線或 ATR 抓取失敗時，`room_threshold` 自動降級至 $3.5\%$ 絕對底線——比舊版固定 $5\%$ **寬鬆**。這是刻意選擇：資料缺失不應把標的誤鎖進「結構封頂危機態」而連帶封鎖整個動態轉倉引擎。降級狀態會在分類理由字串中以 `⚠️` 明確揭露。
6. **大盤總經 API 異常防禦**：
   `get_market_regime()` 回傳 `SYSTEMIC_LIQUIDITY_CRISIS`／`SHORT_GAMMA_CRITICAL`／`NORMAL`／`UNKNOWN` 四值。VIX、VTS、SPY 現價、Gamma Flip、TED Spread 任一抓不到時**不再補備援常數**（過去補 VIX $18$、VTS $0.95$、SPY $510$、Flip $515$——SPY 實際約 $670$ 時「SPY < Flip」永遠不成立，危機 Regime 永遠不會觸發）。各危機條件以三值邏輯判定：能確定成立 → 對應危機；能確定不成立 → `NORMAL`；無法確定 → `UNKNOWN`。進場確認（條件五）把 `UNKNOWN` 視同無法排除危機，fail-closed 不開新倉、不加碼；排程本身不因外部 API 抖動中斷。
   - **無 edge 部署**：未設定 `TUNNEL_URL` 時大盤 GEX 結構上沒有 edge 資料來源（edge 為選配；TED Spread 則會由 core 端經 `fred` 閘門直連 FRED 抓取 `DCPF3M − DTB3` 備援），系統性流動性危機條件**不評估**（視為不成立），Regime 僅由 VIX／VTS／Gamma 危機條件決定——否則 Regime 會因欠缺 GEX 而恆為 `UNKNOWN`、永久鎖死新倉。有 edge 但暫時抓不到時，GEX 無法取得者仍屬未知（TED 則須 edge 與直連 FRED 皆失敗才降級為未知）。
   - **GEX 快取時效**：`fetch_gex_metrics()` 的 last-known-good 快取超過 `MACRO_GEX_STALE_MAX_AGE_SECONDS`（3 天，涵蓋週末）即視為 Gamma Flip 未知，不拿數週前的 Flip 與即時 SPY 比較。`/market` 面板的零 Gamma／流動性狀態判定與 `/force_macro_update` 的 GEX 步驟共用同一門檻：後者遇到過期快取會改走 SPY 即時估算，估算失敗時回報「更新失敗」並揭露快取年齡。
   - **TED Spread 定義**：$\text{TED} = \text{DCPF3M} - \text{DTB3}$（FRED 3 個月 AA 級金融機構商業本票利率 − 3 個月 T-Bill），取兩序列**共同的最新日期**相減，優先由 edge `/macro/liquidity` 計算；未設定 `TUNNEL_URL` 或 edge 失敗／回傳備援時，core 端 `fetch_liquidity_metrics()` 改經 `fred` 限流閘門直連 FRED 抓取 `DCPF3M` 與 `DTB3` 備援計算，僅於 edge 與直連 FRED 皆失敗時才降級為未知。LIBOR 停用後以無擔保的金融 CP 作為銀行融資成本代理，正常環境為正值，$0.5$ 的危機警戒水位沿用。過去用 `SOFR90DAYAVG`（有擔保回購利率的過去 90 天平均）與前瞻的 DTB3 相減，口徑不一致，利率循環中會出現負值。
   - **edge 備援值**：edge 的 `/macro/core_metrics` 與 `/macro/liquidity` 抓不到的欄位回傳 `None`，整批失敗附 `is_fallback: true`；core 端遇到 `is_fallback`（或舊版 edge 的整組常數）一律視為未知，不寫入 KV（其中流動性端會先觸發 core 端直連 FRED 備援，若 FRED 亦失敗才標記備援並視為未知）。
7. **極端單邊 Gamma 分佈 Fallback**：
   當標的期權分佈極端導致累積 GEX 無零交叉點時（`estimate_symbol_gamma_flip <= 0`），Regime III 與 Regime III-B 的 `Spot > GammaFlip` 判定將無法滿足，系統將自動拒絕兩者並導向後續審查，防止在無法界定 Gamma 翻轉線時進行高風險追漲。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/dynamic_rollover/regime_classifier.py`：公開入口 `classify_dynamic_regime()`（分類後寫入前向蒐集紀錄）與分類主體 `_classify_dynamic_regime_impl()`；`RegimeMarketData.rsi_15m` 供做空凱利先驗沿用
- `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py`：**自選標的進場顧問**對 Regime 分類與進場判定（左側／做空六重鐵律，以及多頭建倉的多時間框架擠壓）的消費端——`evaluate_entry_advice()` 與 `/x` 的「🔐 進場檢核」按鈕（`cogs/unified_terminal/symbol_view.py`）使用同一份策略／Regime 分派表，由 30 分鐘深度掃描以獨立通知頻道 `advisory_entry_signal` 推播（見 [`01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md) §5.4）。推播先受總閘門 `WATCHLIST_ADVISOR_DRY_RUN` 約束，擠壓路徑再受 `SQUEEZE_ENTRY_DRY_RUN`、做空路徑（Regime V／`SHORT_SIDE`）再受 `SHORT_ENTRY_DRY_RUN` 約束；前向蒐集 `source="WATCHLIST_ADVISOR"`
- `nexus_core/market_analysis/evaluation_recorder.py`：Regime 分類、進場判定（左側／做空六重鐵律、多頭擠壓）與出場分層訊號的前向蒐集（見 [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md)）
- `nexus_core/market_analysis/dynamic_rollover/models.py`：枚舉 `DynamicRegime`（含 `REGIME_III_B_TREND_CONTINUATION`）, `TradingStrategyMode` 及資料載體 `RegimeMarketData`
- `nexus_core/tests/unit/test_regime_iii_b_trend_continuation.py`：Regime III-B 的分類優先序、$5/6$ 容差、同時段約束、條件一／條件四放寬與乾跑閘門測試
- `nexus_core/market_analysis/dynamic_rollover/constants.py`：所有門檻常數定義與物理約束
- `nexus_core/market_analysis/dynamic_rollover/structural_signals.py`：正負 Gamma 牆體掃描 `_scan_gex_walls()`；Regime III-B 的持續站穩根數統計 `count_structure_held_bars()`（刻意放在這個 stdlib 葉模組，使路由層的 `regime_classifier.py` 與進場確認層的 `opportunity_cost.py` 條件一能共用同一份演算法而不產生循環相依）
- `nexus_core/market_analysis/index_microstructure.py`：`detect_uoa_sto_call_physical_cap()`, `estimate_symbol_gamma_flip()`, `get_market_regime()`
- `nexus_core/market_analysis/vwap_utils.py`：日內加權均價抓取 `fetch_session_vwap()`
- `nexus_core/market_analysis/atr_utils.py`：`compute_atr_15m_from_df()`
- `nexus_core/market_analysis/price_volume_alert.py`：`trim_to_confirmed_15m_bars()`
