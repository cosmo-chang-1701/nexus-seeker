# VIX 戰情階梯 6 階矩陣與動態分數凱利資金配置公式 (VIX Battle Ladder & Dynamic Fractional Kelly Criterion)

## 1. 核心哲學與適用市場環境

### 1.1 逆向流動性定價哲學
在量化期權交易中，最常見的致命錯誤是「在市場平靜時重倉賣期權，在市場暴跌恐慌時停損砍倉」。
- 當市場平靜時（VIX < 15），隱含波動率被壓縮至極致，期權權利金極度廉價。此時賣出賣權（Put）宛如在壓路機前撿一分錢，一旦黑天鵝降臨，微薄的利潤將在瞬間被非線性虧損吞噬；
- 反之，當市場遭遇系統性拋售（VIX 飆升至 25、30 甚至 35 以上），隱含波動率極度超買，市場瀰漫著非理性的恐慌溢價。此時期權賣方收取的權利金具備深厚的安全墊，是長期期望值最高、勝率賠率俱佳的黃金進攻窗口。

Nexus Seeker 將此逆向哲學規格化為 **VIX 戰情階梯（VIX Battle Ladder）**：由低至高劃分為 6 大戰情等級。**VIX 越低，系統越約束賣方行為；VIX 越高，系統越主動放大進攻資金配額**。

### 1.2 分數凱利公式 (Fractional Kelly Criterion) 的資金生存底線
約翰·凱利（John L. Kelly）於 1956 年提出的純凱利公式，旨在最大化長期資產組合的幾何平均增長率。然而，純凱利公式假設交易者具備無限資本且能承受極端的短期回撤（例如 80% 本金回撤）。在真實金融市場中，過度激進的純凱利下注將在遭遇連輸時引發破產或心理崩潰。

因此，系統嚴格採取**分數凱利（Fractional Kelly）體系**：
- 默認採用 **四分之一凱利（Quarter-Kelly, 0.25x）** 至 **半凱利（Half-Kelly, 0.50x）** 縮放；
- 對單筆交易設立物理硬上限（賣方策略最高 5%，買方策略最高 3%）；
- 結合 VIX 歷史分位數進行動態插值，在宏觀極端恐慌時，才謹慎調升至半凱利。

### 1.3 賣方 vs 方向性做空：同一個 VIX，相反的前提
上述逆向哲學**只對「賣出權利金」成立**：高 VIX 等於高權利金溢價，是賣方的安全墊。對**方向性做空**（Long Put、Bear Call Spread、空頭現貨、`SHORT_SIDE`／Regime V）而言，前提正好相反——VIX $\ge 35$ 的恐慌區是投降賣壓出清、政策干預與暴力軋空最密集的時點，追空在此給出最大侵略性等於在最容易被軋的位置加碼。

### 1.4 使用者風險偏好的組合層級旋鈕 (`RiskAppetite`)

上述 VIX 戰情階梯與凱利先驗是**盤中即時**的單筆倉位風控，回答「這一筆現在能下多大」。`RiskAppetite`（`DEFENSIVE`／`AGGRESSIVE`）是正交的另一個旋鈕，回答「動態轉倉引擎整體要TP1 減碼比例與金字塔加碼預算」，作用在 TP1 執行比例、機會成本轉倉 EV 門檻、核心資金部署比例與衛星預算上限四個組合層級參數上，兩者不互相覆寫。

`DEFENSIVE` 為現行、已上線的預設行為，未選擇的使用者一律沿用，零行為變化；`AGGRESSIVE` 的數值全部來自 [`04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.10 的 2025 回測動能進攻型模式（採用當時依據為早期引擎版本「報酬／MDD／Sharpe 三項皆優於 Defensive」）。⚠️ 2026-09-23 以現行程式碼與 **Sortino 為主**的判準重跑，Defensive（1.45）優於 Aggressive（1.13），此前提已不成立；是否調整屬人工決策，參數尚未變更。詳細數值見 §4.4 與 [`07_downside_risk_sortino_var_cvar.md`](07_downside_risk_sortino_var_cvar.md)。

因此系統以**交易意圖**（`classify_trade_intent()`）分流，而不是以 `"STO"`／`"BTO"` 字串分流：

| 交易意圖 | 範例 | VIX 乘數 | 凱利勝率先驗 |
| :--- | :--- | :--- | :--- |
| `PREMIUM_SELL` | `STO_PUT`、`STO_CALL`、Covered Call、CSP、Short Put、Bull Put | 階梯 `sizing_multiplier`（單調遞增至 $2.0$） | 賣方 Delta 映射 (§2.2) |
| `DIRECTIONAL_LONG` | `BTO_CALL`、Buy Shares、Bull Call Spread | 階梯 `sizing_multiplier` | `LONG` 先驗表 |
| `DIRECTIONAL_SHORT` | `BTO_PUT`、Long Put、Bear Call／Put Spread、`SHORT_SIDE`、`OPEN_SHORT` | **倒 U 形** `short_sizing_multiplier`（上限 $1.0$） | `SHORT` 先驗表（結構性不高於 `LONG`） |

做空係數與先驗**刻意不是機械翻轉**——把倍率取負或把先驗反轉，只是用一個未經驗證的假設取代另一個。校準前一律取保守值，由 [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) 的工具產出建議、人工審核後以 PR 修改。

---

## 2. 數學模型與量化推導

### 2.1 凱利公式推導 (Capital Growth Maximization)
設單筆交易的資金下注比例為 $f$。當獲勝時，淨賠率為 $b$（每下注 1 單位淨賺 $b$ 單位）；失敗時損失全部下注額 1 單位。設獲勝概率為 $p$，失敗概率為 $q = 1 - p$。
經過 $N$ 次交易後，投資組合的總資產增長率期望值為：
$$G(f) = \mathbb{E}[\ln(W_N / W_0)] = p \ln(1 + b f) + (1 - p) \ln(1 - f)$$

為了求解最佳資金下注比例 $f^*$，對 $f$ 進行一階求導並令導數為零：
$$\frac{d G}{d f} = \frac{p \cdot b}{1 + b f} - \frac{1 - p}{1 - f} = 0$$
$$p \cdot b (1 - f) = (1 - p)(1 + b f)$$
$$p b - p b f = 1 + b f - p - p b f$$
$$p b - 1 + p = b f \implies f^* = \frac{p b - (1 - p)}{b} = p - \frac{1 - p}{b}$$

### 2.2 期權交易的勝率 ($p$) 與賠率 ($b$) 映射模型
選擇權具備非線性的合約特徵，系統依據 BSM 定價 Greeks 與預期波幅進行精確映射：

#### 1. 賣方策略 (STO_PUT / STO_CALL)
- **勝率映射**：賣方的主要獲利來源是期權歸零失效，其到期處於價外的理論概率由 Delta 近似：
  $$p_{\text{STO}} = 1.0 - |\Delta_{\text{BSM}}|$$
- **賠率映射**：收益為收取的權利金（Bid），承擔的最大保證金風險為 $\text{Margin Required}$：
  $$b_{\text{STO}} = \frac{\text{Bid}}{\text{Margin Required}}$$

#### 2. 買方策略 (BTO_CALL / BTO_PUT)
- **勝率映射**：買方期權在到期日具備內含價值的概率由 Delta 定義：
  $$p_{\text{BTO}} = |\Delta_{\text{BSM}}|$$
- **賠率映射**：潛在期望收益由 7 天預期波幅（Expected Move）扣除買入權利金（Ask）決定：
  $$\text{Potential Profit} = \max(0, \text{Expected Move} - \text{Ask})$$
  $$b_{\text{BTO}} = \frac{\text{Potential Profit}}{\text{Ask}}$$

### 2.3 分數凱利縮放與物理倉位上限
由核心函式 `kelly_position_fraction()` 實現縮放與截斷：
$$f_{\text{allocated}} = \max\Big(0.0, \; \min\big(f^* \times \text{kelly\_scale}, \; \text{Cap}\big)\Big)$$
- 若 $b \le 0$ 或 $f^* \le 0$：期望值為負，強制 $f_{\text{allocated}} = 0.0$；
- **賣方倉位天花板**：$\text{Cap}_{\text{STO}} = 0.05$（單筆最高不超過總資金 5%）；
- **買方倉位天花板**：$\text{Cap}_{\text{BTO}} = 0.03$（單筆最高不超過總資金 3%）。

### 2.4 VIX 歷史分位數動態線性插值模型
系統採樣 VIX 歷史 10 年分佈，設定第 90 百分位上限：
$$\text{VIX}_{\text{upper\_10}} = 29.5, \quad \text{VIX}_{\text{ceiling}} = 45.0$$

當市場 VIX 突破 29.5 時，系統啟動動態 Kelly 縮放，在 29.5 至 45.0 之間對帳戶風險額度進行線性插值放大：
$$t = \min\left( \frac{\text{VIX} - 29.5}{45.0 - 29.5}, \; 1.0 \right)$$
$$\text{Kelly Scale Factor} = 1.0 + 0.5 t \quad (\in [1.0, 1.5])$$
$$\text{Effective Risk Limit} \leftarrow \text{Current Risk Limit} \times \text{Kelly Scale Factor}$$

### 2.5 日曆 Vanna 與尾部風險折價 (Calendar Vanna & Tail Risk Haircuts)
1. **日曆事件 Vanna 折價**：
   若標的距離重大事件（如財報、FDA 開牌）小於 72 小時：
   $$w_{\text{vanna}} = 1.5 + \max\left(0, \frac{72.0 - \text{TTE}}{72.0}\right)$$
   $$\text{Current Risk Limit} \leftarrow \text{Current Risk Limit} \times \left(\frac{1}{w_{\text{vanna}}}\right)$$
   （2026-12 起 `/x` 也傳入 `event_tte_hours` 套用此折價，並以 `OptimizationResult.event_haircut = round(1/w, 4)` 揭露，見 §5.8。）
2. **高尾部風險 Gamma 脆性折價**：
   若標的微觀結構顯示正 Gamma 枯竭（$\text{is\_high\_tail\_risk} == \text{True}$），風險限額直接砍半：
   $$\text{Current Risk Limit} \leftarrow \text{Current Risk Limit} \times 0.50$$

### 2.6 方向性做空的倒 U 形 VIX 乘數
$$m_{\text{VIX}}^{\text{short}}(\text{VIX}) = \begin{cases}
0.50 & \text{VIX} < 15\\
0.75 & 15 \le \text{VIX} < 18\\
1.00 & 18 \le \text{VIX} < 30\\
0.50 & 30 \le \text{VIX} < 35\\
0.00 & \text{VIX} \ge 35 \quad \text{（禁止新開空單）}\\
0.50 & \text{VIX 未知}
\end{cases}$$

VIX 未知時刻意**不**沿用 `get_vix_tier(None)` 的 Ready（$1.0$）：那個預設是為了「資料遺失時不要硬拒所有賣方訊號」，對做空而言，資料抓取失敗絕不能是最寬鬆的情況。

### 2.7 方向感知的凱利勝率先驗
`ExecutionRouter` 與做空倉位 (`short_entry_sizing.py`) 共用單一先驗表 `kelly_priors.py`：

$$p_{\text{LONG}}(\text{RSI}) = \begin{cases} 0.55 & \text{RSI} < 50\\ 0.45 & \text{RSI} \ge 50 \end{cases}, \qquad
p_{\text{SHORT}}(\text{RSI}) = \min\Big(\begin{cases} 0.45 & \text{RSI} < 50\\ 0.40 & \text{RSI} \ge 50 \end{cases},\ p_{\text{LONG}}(\text{RSI})\Big)$$

$$f = \text{clip}\Big(0.5 \times \big(p - \tfrac{1-p}{1.8}\big),\ 0,\ \text{Cap}_{\text{side}}\Big), \qquad \text{Cap}_{\text{LONG}} = 0.15,\ \text{Cap}_{\text{SHORT}} = 0.10$$

外層 $\min$ 是**結構性夾制**：即使日後誤改表，做空先驗也不會比做多激進。RSI 缺失時取該方向所有桶的最小值。多頭路徑與改動前位元一致（`RSI < 50 ⇒ 0.55`，賠率 $1.8$，Half-Kelly，封頂 $15\%$）。

### 2.8 候選交易的部位 Delta 投影乘數
NRO 以帶號合約 Delta 投影新部位對組合 Delta 的影響，乘數回答「**買進還是賣出該工具**」，不是「方向看多還是看空」：

$$\Delta_{\text{position}} = \Delta_{\text{contract}} \times s, \qquad s = \begin{cases} -1 & \text{賣出 (STO／Short Put／Bear Call／CSP／空頭現貨)}\\ +1 & \text{買進 (BTO_CALL／BTO_PUT／Long Put／現貨)} \end{cases}$$

買進 Put 的 $\Delta_{\text{contract}} < 0$ 已表達空頭，$s = +1$；若以「是否為空頭意圖」當乘數，會得到 $-0.5 \times -1 = +0.5$，把買進的 Put 當成增加多頭 Delta。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([啟動風控優化器 NRO / 倉位配置]) --> FetchVIX[獲取即時 VIX 與宏觀數據]

    FetchVIX --> VIXTierCheck{VIX 水位落在哪一階梯?}

    VIXTierCheck -->|VIX < 15.0| TierDormant["⚪ 休兵 Tier: STO 策略強制阻斷<br/>配額 0.0x / 禁止開倉"]
    VIXTierCheck -->|15.0 <= VIX < 18.0| TierCaution["🟡 少買 Tier: 謹慎進場<br/>STO Delta Cap -0.12 / 配額 0.5x"]
    VIXTierCheck -->|18.0 <= VIX < 24.0| TierReady["🟠 摩拳擦掌 Tier: 標準配置<br/>STO Delta Cap -0.20 / 配額 1.0x"]
    VIXTierCheck -->|24.0 <= VIX < 30.0| TierAggressive["🔴 大買 Tier: 主動進攻<br/>STO Delta Cap -0.20 / 配額 1.2x"]
    VIXTierCheck -->|30.0 <= VIX < 35.0| TierHeavy["🔴 重砲進場 Tier: 積極加碼<br/>STO Delta Cap -0.25 / 配額 1.5x"]
    VIXTierCheck -->|VIX >= 35.0| TierExtreme["🟥 All-in Tier: 終極逆向進攻<br/>STO Delta Cap -0.35 / 配額 2.0x<br/>啟用 Half-Kelly 0.50 覆寫"]

    TierDormant --> RejectTrade[終止操作 / 拒絕信號]
    TierCaution --> CalcKelly[計算勝率 p 與賠率 b]
    TierReady --> CalcKelly
    TierAggressive --> CalcKelly
    TierHeavy --> CalcKelly
    TierExtreme --> CalcKelly

    CalcKelly --> KellyFormula[計算純凱利 f* = p - 1-p / b]
    KellyFormula --> ApplyScaling["應用分數縮放與 Cap<br/>STO: 5% / BTO: 3%"]

    ApplyScaling --> InterpCheck{VIX > 29.5?}
    InterpCheck -- 是 --> DynamicInterp["線性插值放大 Risk Limit<br/>最高放大 1.5x"]
    InterpCheck -- 否 --> HaircutCheck

    DynamicInterp --> HaircutCheck{檢查重大事件與尾部風險}
    HaircutCheck -->|TTE < 72小時| VannaCut[應用 Vanna Haircut: 乘 1 / w_vanna]
    HaircutCheck -->|高尾部風險| TailCut[Gamma 脆性: 風險限額砍半 x0.5]
    HaircutCheck -->|無異常| OutputPosition

    VannaCut --> OutputPosition[輸出最終建議開倉合約口數 safe_qty]
    TailCut --> OutputPosition
```

交易意圖分流（`optimize_position_risk` / `analyze_symbol` / Stage 1 Macro 共用同一個分類；VTR 自動進場已隨 NRO 掃描移除）：

```mermaid
flowchart TD
    Strategy["策略字串"] --> Classify{"classify_trade_intent()"}
    Classify -- "PREMIUM_SELL" --> Seller["賣方階梯<br/>Dormant 拒絕 / 乘數至 2.0x<br/>All-in 繞過衰減 + 分位數 Kelly 放大"]
    Classify -- "DIRECTIONAL_LONG" --> Long["階梯 sizing_multiplier<br/>PCR < 0.6 買方減碼"]
    Classify -- "DIRECTIONAL_SHORT" --> Short{"做空乘數 = 0?<br/>(VIX >= 35)"}
    Short -- 是 --> Block["拒絕：做空新倉暫停 (軋空／投降區)"]
    Short -- 否 --> ShortSize["倒 U 形乘數 (上限 1.0x)<br/>不適用 All-in 繞過 / 分位數 Kelly 放大<br/>不套用 PCR 減碼、不套用 kelly_override"]
    Seller --> Sign["position_delta_sign() 投影部位 Delta"]
    Long --> Sign
    ShortSize --> Sign
```

---

## 4. 關鍵具名常數與物理約束

### 4.1 VIX 戰情階梯 6 階矩陣 (`VIX_LADDER_CONFIG`)

| 階梯名稱 (Tier) | VIX 區間 $[V_{\min}, V_{\max})$ | 訊號許可 (`allow_signal`) | STO Delta 上限 (`sto_delta_cap`) | 倉位乘數 (`sizing_multiplier`) | 做空倉位乘數 (`short_sizing_multiplier`) | 凱利覆寫 (`kelly_fraction_override`) | 狀態視覺 |
|---|---|---|---|---|---|---|---|
| **休兵 (Dormant)** | $[0.0, 15.0)$ | `False` | $0.00$ | $0.0\times$ | $0.50\times$ | `None` | ⚪ 灰色 |
| **少買 (Caution)** | $[15.0, 18.0)$ | `True` | $-0.12$ | $0.5\times$ | $0.75\times$ | `None` | 🟡 金黃 |
| **摩拳擦掌 (Ready)** | $[18.0, 24.0)$ | `True` | $-0.20$ | $1.0\times$ | $1.00\times$ | `None` | 🟠 橙色 |
| **大買 (Aggressive)** | $[24.0, 30.0)$ | `True` | $-0.20$ | $1.2\times$ | $1.00\times$ | `None` | 🔴 紅色 |
| **重砲進場 (Heavy)** | $[30.0, 35.0)$ | `True` | $-0.25$ | $1.5\times$ | $0.50\times$ | `None` | 🔴 深紅 |
| **All-in (Extreme)** | $[35.0, 999.0)$ | `True` | $-0.35$ | $2.0\times$ | $0.00\times$（禁止新空單） | $0.50$ (Half-Kelly，做空不適用) | 🟥 暗紅 |

VTR 自動進場已隨 NRO 期權掃描移除，原本的 VTR 許可設定欄位也已刪除；VTR 持倉管理僅處理既有虛擬部位。

### 4.2 歷史分位數與風控參數 (`VIX_QUANTILE_BOUNDS`)

| 常數名稱 | 數值 / 設定 | 物理約束與代碼功能 | 核心程式碼路徑 |
|---|---|---|---|
| `upper_10` | `29.5` | VIX 歷史第 90 百分位，動態 Kelly 插值觸發起點 | `nexus_core/config.py` |
| `vix_ceiling` | `45.0` | 動態 Kelly 線性插值天花板，防止無窮外推 | `nexus_core/market_analysis/risk_engine.py` |
| `sto_kelly_cap` | `0.05` ($5.0\%$) | 單筆賣方交易佔總資本之凱利物理硬上限 | `nexus_core/market_analysis/strategy/liquidity_risk.py` |
| `bto_kelly_cap` | `0.03` ($3.0\%$) | 單筆買方交易佔總資本之凱利物理硬上限 | `nexus_core/market_analysis/strategy/liquidity_risk.py` |
| `event_tte_limit` | `72.0` 小時 | 觸發日曆 Vanna 隱含 Delta 折價的時間窗口 | `nexus_core/market_analysis/risk_engine.py` |
| `SHORT_VIX_UNKNOWN_MULTIPLIER` | `0.5` | VIX 未知時的做空乘數（不沿用 Ready 的 1.0） | `nexus_core/config.py` |

### 4.3 凱利勝率先驗表 (`KELLY_WIN_RATE_PRIORS`，`KELLY_PRIOR_STATUS = "PRE_CALIBRATION"`)

| 方向 | RSI $< 50$ | RSI $\ge 50$ | 賠率 `KELLY_PRIOR_ODDS` | 縮放 `KELLY_PRIOR_SCALE` | 上限 `KELLY_PRIOR_CAP` | 程式碼路徑 |
|---|---|---|---|---|---|---|
| `LONG` | $0.55$ | $0.45$ | $1.8$ | $0.5$ | $0.15$ | `nexus_core/market_analysis/kelly_priors.py` |
| `SHORT` | $0.45$ | $0.40$ | $1.8$ | $0.5$ | $0.10$ | `nexus_core/market_analysis/kelly_priors.py` |

### 4.4 使用者風險偏好查表 (`RiskAppetite` / `RiskProfile`)

| 欄位 (`RiskProfile`) | `DEFENSIVE`（預設） | `AGGRESSIVE` | 消費端 |
|---|---|---|---|
| `tp1_ratio` | $0.50$（現行行為） | $0.30$ | `anti_washout.py::_evaluate_microstructure_tp_ladder` TP1 執行比例 |
| `max_satellite_budget_pct` | $0.15$ | $0.25$ | `pyramid_add.py` 條件七單筆衛星預算上限 |

$\text{resolve\_risk\_profile}(\text{appetite})$ 對未知值或 `None` 一律 fail-safe 回退 `DEFENSIVE`（大小寫不敏感）。既有消費端皆在各自函式入口**解析一次後往下傳**，不在熱路徑迴圈內對每筆持倉重複查表。


---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 VIX < 15.0 休兵狀態一票否決 (Dormant Tier Lockout)
當 VIX 低於 15.0 時，市場波動率過低。若有交易員嘗試執行 STO 賣方建倉，`risk_engine.py:275` 設置絕對熔斷：
```python
if macro_data.vix < 15.0 and intent == "PREMIUM_SELL":
    logger.info(f"NRO Reject: VIX {macro_data.vix:.1f} is in Dormant tier. STO entry forbidden.")
    return OptimizationResult(
        suggested_contracts=0, exposure_pct=0.0, warnings=["VIX Dormant: STO 禁用"]
    )
```
此規則直接返回 `suggested_contracts = 0`，防止在低波動死水區過早消耗保證金。

### 5.1a VIX 未知時 fail-closed (Unknown VIX Guard)
VIX 一律取即時報價（`get_vix_spot_strict()`），抓不到時回傳 `None`，**不再以 $18.0$ 之類的常數冒充**，空 DataFrame 也不寫入 6 小時快取。`get_vix_tier(None)` 仍回傳 Ready 階梯，只供不涉及新曝險的顯示用途；倉位優化器 (`risk_engine.py`) 以 `vix_unknown=True` 明確走 fail-closed：
- **賣方新倉**（`PREMIUM_SELL`）：一律 $0$ 口，警示「VIX 資料不足：暫停賣方新倉」。
- **方向性做空**：套用 `SHORT_VIX_UNKNOWN_MULTIPLIER`（$0.5$，見 §2.6）。
- **做多買方**：風險額度維持 `risk_limit` 基準，不套用任何 $> 1$ 的 VIX 放大乘數。

**重試規則**（`services/market_data_service/fundamentals.py` 的 `_vix_quote_snapshot`，`get_vix_spot_strict()` 與 `get_macro_environment()` 共用）：
- 第一次抓不到時，先清掉 `^VIX` 的失敗報價快取（失敗結果會快取 15 秒）再重抓一次；只清失敗結果，期間其他呼叫端寫入的成功報價保留並直接採用。
- 全程序每 15 秒最多重試一次；重試冷卻中或 Yahoo 429 冷卻中，不清快取、不重試。
- `/x` 另在首輪總經 VIX 未知時，等 Yahoo 互動佇列排空後再呼叫一次 `get_macro_environment()`（呼叫前只清 `^VIX` 的失敗報價快取，確保是真的重抓、不受上述 15 秒重試冷卻限制；期間若已出現成功報價，`/x` 補抓直接採用該值、不重抓；只以非 `None` 的新值合併，Yahoo 冷卻中或排空逾時則不清快取、不補）。
- 單次 `/x` 的總經抓取路徑（首輪＋補抓）抓 `^VIX` 通常最多 3 次（首輪 1 次、重試 1 次、補抓 1 次）；補抓時若距上次重試已滿 15 秒，補抓內可再重試 1 次，故最多 4 次，不含體制計算。
- **仍失敗即 fail-closed**：回傳 `None`，不以過期值、日線收盤或常數代替，上列各方向規則照常套用。

embed 一律標示「VIX 資料不足」（倉位不放大、賣方新倉暫停），大盤 Regime 判定同樣無法確認波動環境時暫停進攻（見 [`../strategies/01_regime_routing_matrix.md`](../strategies/01_regime_routing_matrix.md)）。

### 5.1b 期權決策數據降級時的倉位縮減 (Options Data Degradation Guard)
`/x` 的 Kelly 建倉額度原本在個股 IV 缺失時靜默以 $0.40$ 佔位值代入，IV Rank／PCR 缺失與 GEX 快取降級也完全不影響口數。`optimize_position_risk()` 新增兩個參數（預設值維持舊行為，其他呼叫端逐位元不變）：
- `stock_iv_unknown=True`：比照 §5.1a 的 fail-closed——**賣方新倉**一律 $0$ 口（權利金與保證金都由 IV 推導，佔位 IV 算出的口數沒有意義）；其他方向視同一項降級。
- `data_degraded_reasons`：非空即對風險額度套用 `_DATA_DEGRADED_HAIRCUT`（$0.5$），warnings 列出「期權數據降級（原因、…）：倉位減半」。套用位置在 All-in 模式重設 `current_risk_limit` 之後，不會被覆寫。**降級係數是獨立於 IV 的風險額度係數**（不碰 IV、也不隨 §5.8 的 `iv_ratio_adjust` 改變，2026-12 起仍為 $\times 0.5$ 不變），並以 `OptimizationResult.degraded_haircut`（套用時為 $0.5$，否則 `None`）供 `/x` 呈現；`/x` 在收合狀態（§5.8）不再印「倉位減半」警示，只在 0 口原因標「降級後額度不足」。

`symbol_deep_dive.py` 收集的降級原因：IV Rank 缺失、Volume PCR 缺失、OI PCR 缺失（與呈現層同一取值定義；即時值缺失但有 ≤96h 快取可呈現時，原因改為「OI PCR 僅快取」，仍套用 ×0.5，2026-11-13 #225）、GEX `_is_stale_cache`。結算日痛點偏離不再列入 Kelly 降級原因（2026-11-13 #226）：它是日曆狀態而非期權數據降級，已由賣方前提「結算窗❌」把關，不再縮減額度（見 [`../valuation_pricing/02_expected_move_and_max_pain.md`](../valuation_pricing/02_expected_move_and_max_pain.md) §5.2a）。同處 `risk_limit` 的備援值由誤植的 $0.05$ 改為 DB 預設的 $15.0$（百分比單位）。

### 5.2 賠率為零或為負防護 (Zero or Negative Odds Guard)
若因為數據延遲或深度價外，期權權利金報價為零（`bid <= 0`）或潛在利潤為負，賠率 $b \le 0$。若直接套入公式將引發除以零錯誤。`risk_engine.py:229` 設置前置防護：
```python
if odds <= 0:
    return 0.0
```
保證在無實質勝率空間時，輸出倉位配額精確為零。

### 5.3 部位方向的推導：`quantity` 正負號優先，策略字串僅為候選交易的代理
NRO 倉位模型的 $\text{val\_adj\_unit\_delta}$ 需要知道一筆**尚未成交**的候選交易會帶來多頭還是空頭曝險，而候選交易還沒有 `quantity`，只有策略標籤。

早期實作在三個檔案裡各自寫了 `-1 if "STO" in strategy else 1`。該判定只涵蓋「賣出選擇權收權利金」一種空頭形式，對做空進場系統新增的路徑（`SHORT_SIDE`、`Long Put`、`Bear Call Spread`、空頭現貨）**全部誤判為多頭**，使倉位模型把一筆空單當成「增加多頭 Delta」來編列預算，`safe_qty` 因此落在風險帶的錯誤一側。

現行作法把兩個語意拆成兩個單一來源函式，理由與 `kelly_position_fraction` 相同——同一個判斷散在多處必然漂移：

- `position_delta_sign()`：投影用的 Delta 乘數（買進 $+1$／賣出 $-1$，見 §2.8）。`STO` 的比對排除 `STOCK`，否則 `LONG_STOCK` 會被誤判為賣出。
- `classify_trade_intent()`：三種交易意圖，VIX 閘門與凱利先驗的分流鍵。
- `is_short_exposure_strategy()`：淨方向布林旗標（方向性做空，或賣出 Call）。Short Put／CSP 是看多的賣方，回傳 `False`。**不可拿它當 Delta 乘數**。

⚠️ 此函式是**代理判定**，不是權威來源。已成交部位一律以 `quantity` 正負號為準。

### 5.4 VIX 戰情階梯與凱利勝率先驗的方向感知化
做空進場系統上線時，本篇兩個模型都建立在「多頭或賣出權利金」的前提上：閘門以 `"STO"`／`"BTO"` 字串為鍵（方向性做空不經過任何一道）、VIX $\ge 35$ 給追空最大侵略性、凱利先驗 `RSI < 50 ⇒ 勝率較高` 是多頭均值回歸先驗。現已逐項改為以交易意圖分流：

| 消費端 | 修正 |
| :--- | :--- |
| `optimize_position_risk` | Dormant 拒絕限 `PREMIUM_SELL`；做空改用倒 U 形乘數，$0$ 時回傳 0 口（宏觀資料缺失時同樣判定）；All-in 繞過與分位數 Kelly 放大不適用做空；PCR $< 0.6$ 減碼限 `DIRECTIONAL_LONG`（原本連 `BTO_PUT` 也被砍） |
| `strategy/analyze.py` | `vix_sizing_multiplier` 依意圖取值；`kelly_fraction_override` 不套用於做空；輸出 `trade_intent` |
| `trading_service/execution.py` Stage 1 | STO 拒絕限 `PREMIUM_SELL`；新增做空乘數 $0$ 拒絕 |
| VIX 狀態欄位 | 顯示意圖專屬乘數並標示「做空倉位乘數」；`0.0` 不再被 `or` 當成缺值而顯示為 $1.0$ |
| `ExecutionRouter` | `MarketCondition.side`（預設 `LONG`）查 `kelly_priors.py`；目前只發多頭訊號，行為不變 |

**校準證據**：2026-09 的離線試跑顯示做空期望值隨 VIX 單調惡化（VIX $\ge 35$ 為 $-0.30\text{R}$，區間完全在零以下），支持極端區乘數為 $0$，但不支持中段乘數 $1.0$；凱利勝率實測亦低於現行先驗。當時未修改常數，基準數據與調整準則見 [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.8–§5.9。

**刻意不改**：`get_macro_risk_metrics` 的 `heat_limit = 80 \times \text{sizing\_multiplier}` 是**組合層**保證金熱度上限，不是單筆倉位，對多空部位一視同仁；`hedge_monitor_service` 的階梯跳動提醒屬資訊性通知。

### 5.5 `RiskAppetite` 未設定時的逐位元不變保證

新增 `user_settings.risk_appetite` 欄位（`v076` migration，`TEXT DEFAULT 'DEFENSIVE'`，無 `CHECK` 約束）時的硬性驗收標準：**未設定或設定失敗的使用者，行為必須與改動前逐位元相同**。`resolve_risk_profile()` 讀取失敗（例如 `get_full_user_context` 例外）時三個消費端一律各自 `try/except` 回退 `resolve_risk_profile(None)` → `DEFENSIVE`，其數值與改動前的硬編碼常數完全相等，不存在「讀取失敗時退回一個新預設值」的分歧空間。`tests/unit/test_risk_appetite.py` 對三個消費端各有專屬的 `DEFENSIVE` 逐位元不變回歸測試。

`risk_appetite`（`RiskProfile`／`resolve_risk_profile()`，TP1 減碼比例與衛星預算）與「體制風控模式」`regime_profile_mode`（`RegimeRiskProfile`，MDD 守門門檻與倉位上限的基準／擴張切換）是兩個互不影響的設定，後者見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.24。

### 5.6 All-in 模式的宏觀修正因子繞過 (Bypass Attenuation in All-in Mode)
在一般市場狀況下，若原油暴漲或 Skew 偏大，宏觀修正因子（$d_{\text{oil}}, d_{\text{regime}}$）會衰減風險限額。然而，當 $\text{VIX} \ge 35.0$ 時，系統判定這屬於歷史級世紀大底，此時若繼續套用原油或偏斜衰減將錯失最佳逆向建倉良機。因此 `risk_engine.py:296` 特別設計：
```python
if vix_spot is not None and vix_spot >= 35.0:
    current_risk_limit = risk_limit * d_vix  # d_vix = 2.0
    warnings.append("VIX Extreme: All-in 模式啟動")
```
直接以雙倍基準限額（$2.0\times$）繞過衰減，全力提供流動性支持。**方向性做空不適用**：做空在此區乘數為 $0$，已在前置閘門拒絕；即使日後校準放寬，也不應繞過油價與 Regime 衰減。

---

### 5.x /x 面板 Kelly 欄位的單位（2026-10-07）

`/x` 的「安全建倉額度」以**賣出 16Δ Put**為參考單位。單口 β 加權 Delta（SPY 等值股數）與 NRO 風險優化器（`optimize_position_risk`）同定義：

$$\text{unit\_weighted\_delta} = 0.16 \times \beta \times \frac{S}{S_{SPY}} \times 100$$

β 取 `calculate_beta_strict(日線, SPY)`，重疊資料不足 60 筆時以 1.0 計並列入降級原因「Beta 資料不足」。舊版寫死 0.16，少乘了後三項，在高 β、股價相對 SPY 偏低的標的上口數被高估、曝險 % 被低估。欄位另顯示 β 與單口 SPY 等值股數，0 口時說明原因。現貨建倉部位以擠壓等級（strategies/10）為準，兩者並列。

> **（2026-12 修訂）** 本節描述的單口 Delta 算式在 `/x` 已改為純 β 加權（不再乘 IV 比），0 口原因也改為收合單行，細節見 §5.8；下列內容仍適用於其他呼叫端與 `unit_adj_delta`／`risk_budget_shares` 欄位語意。

**0 口原因的呈現欄位（僅呈現，不參與 sizing）**：`OptimizationResult` 新增 `unit_adj_delta`（$|\text{val\_adj\_unit\_delta}|$，單口含 IV 調整的 SPY 等值股數）與 `risk_budget_shares`（$\text{max\_safe\_shares} \mp \text{current\_delta}$：單口 Delta 為正取減、為負取加；單口 Delta 為 0 時為 `None`），皆四捨五入至 2 位、預設 `None`，僅在 `optimize_position_risk` 最後的回傳帶入，提前返回路徑與 `suggested_contracts` 不變。`/x` 在 0 口時：`risk_budget_shares` $\le 0$ 顯示「組合既有 β 加權 Delta 已用盡可用額度」；否則顯示「單口 ≈X 股 SPY 等值（含 IV 調整）> 可用額度 ≈Y 股」；欄位為 `None` 時沿用「單口 β 加權 Delta 已超過可用風險額度」。IV 比分母揭露：`OptimizationResult` 另有僅呈現的 `iv_ratio_stock_iv`、`iv_ratio_ref_iv`、`iv_ratio_ref_source`（"VIX"＝取自 macro VIX／"預設"＝0.16 備援），舊版 0 口原因行據此印「×IV比5.00(93.5%÷VIX18.7%)」；欄位缺失時維持原文。**（2026-12 起 `/x` 不再使用 IV 比）**：`/x` 以 `iv_ratio_adjust=False` 呼叫，這三個欄位在 `/x` 一律為 `None`，0 口原因與展開子行都不再出現「×IV比」或 `IV÷VIX` 算式，見 §5.8；其他呼叫端（15 分鐘掃描、terminal/analysis）仍帶這三個欄位，行為不變。

### 5.7 賣 Put 的現金擔保上限、無對沖折抵與 /x 倉位用 IV

僅適用賣出 Put 類策略（`is_short_put_strategy()`：`STO_PUT`／`CSP`／`Short Put`／`Cash Secured Put`／Bull Put 價差）。Short Call／Covered Call 維持原路徑，負 β 加權 Delta 對多頭組合仍是合法的對沖。

1. **無負 β 對沖折抵**：賣 Put 的下行風險是個股被指派，統計上 $\approx 0$ 或為負的 β 無法對沖它。$\beta \le 0$ 時帶號單口 Delta 為負，舊邏輯走 `else` 分支並把既有多頭部位算進預算；現在 `val_adj_unit_delta < 0` 時取量值，賣 Put 一律消耗多頭側預算。價差亦適用。
2. **現金擔保硬上限**（僅裸賣／現金擔保 Put，價差的擔保金是價差寬度，不套用）：$|\beta| \to 0$ 時 Delta 預算不再限制口數（`/x WMT`，β −0.09 曾建議 28 口、約 $327K 接貨名目）。

$$\text{cap} = \max\left(0, \left\lfloor \frac{\text{可動用現金}}{\text{每口擔保}} \right\rfloor\right),\quad \text{可動用現金} = \text{現金儲備} - \text{未平倉 Short Put 擔保金}$$

CSP 上限的可動用現金只計現金儲備減未平倉 Short Put 擔保金（`short_put_collateral()`，價差已淨額；BOXX 為 ETF，無法直接擔保 CSP）；`/dash` 的可動用現金顯示則另計現金等價物。每口擔保：`/x` 無指定履約價，取 `現價 × 100`（OTM Put 的保守上界）；掃描與手動分析取候選合約 `strike × 100`，缺值才用現價。口數超過 cap 時截斷並重算投影 Delta、避險股數與曝險 %，警告 `擔保上限 N 口（現金 $X）`；cap 為 0 時警告 `現金擔保不足：暫停賣方新倉`（含「暫停」，使 /x 不再印出假的 Delta 0 口原因）。現金儲備未設（0）不套用上限，警告 `未設現金儲備：無擔保上限`；讀取持倉失敗同樣不阻斷 sizing，警告 `持倉讀取失敗：無擔保上限`。以上字串皆 $\le 20$ 字（/x embed 字數餘裕極小）。
3. **/x 參考 Delta 帶號**：引擎的方向乘數預期**帶號合約 Delta**，/x 傳入 $-0.16 \times \beta \times S/S_{SPY} \times 100$（策略 `STO_PUT`）；顯示欄位 `kelly_unit_weighted_delta` 維持正的量值。
4. **/x 倉位用 IV**（2026-12 起僅決定顯示與降級原因：`/x` 的單口 Delta 不再乘 IV÷VIX 比，見 §5.8，IV 缺失仍使賣方新倉 fail-closed 為 0 口）：規則與呈現層完全一致——`LIVE_IV` 且 `current_iv_dte` $\le 2$ 且未做尺度修正視為近到期；有跨式反推 IV 且（近到期或與 `current_iv` 背離 $\ge 2$ 倍）時，倉位改用跨式 IV；近到期但無跨式可校驗時沿用原值，並列入降級原因「近到期 IV 未校驗」（觸發資料降級減半）。IV 被低估會縮小 $IV_{stock}/IV_{SPY}$ 而放大口數，故不再用近到期的失真值。上限／背離門檻皆為 `PRE_CALIBRATION／僅呈現` 未校準值。

### 5.8 /x 純 β 計算、事件／降級係數與收合展開規則（2026-12，僅 /x）

**純 β（移除 IV÷VIX 比）**：`optimize_position_risk()` 新增 keyword 參數 `iv_ratio_adjust: bool = True`。為 `True`（預設、既有行為）時單口 Delta 為 $\text{unit\_weighted\_delta} \times \dfrac{\text{stock\_iv}}{\max(\text{spy\_iv},\ 0.01)} \times \text{position\_delta\_sign}$；`False` 時只用 β 加權 Delta：
$$\text{val\_adj\_unit\_delta} = \text{unit\_weighted\_delta} \times \text{position\_delta\_sign}$$
理由是 β 已含系統性風險，再乘 IV÷VIX 比會 Beta 與 IV 雙重計量。**只有 `/x`**（`symbol_deep_dive.py`）傳 `iv_ratio_adjust=False`，且此時 `iv_ratio_stock_iv`／`iv_ratio_ref_iv`／`iv_ratio_ref_source` 一律回 `None`；**terminal/analysis 與其他呼叫端不傳此參數（15 分鐘巡邏已不再呼叫優化器），維持預設 `True`，逐位元不變**。副作用：高 IV／低 VIX 標的的 `/x` 建議口數會比舊版大（舊版 IV÷VIX = 5x 的標的最多放大約 5 倍），屬刻意的風控放寬；`/x` 因此也不再間接受引擎 ×1.4 事件加載影響（見 [`../valuation_pricing/04_ivr_regime_and_seller_lockout.md`](../valuation_pricing/04_ivr_regime_and_seller_lockout.md) §5.4）。

**獨立係數（僅呈現欄位）**：`OptimizationResult` 新增兩個預設 `None` 的欄位，不參與 sizing，只揭露已套用的係數：
- `event_haircut`：重用 §2.5 的日曆 Vanna 折價（TTE < 72 小時），$= \text{round}(1/w_{\text{vanna}}, 4)$，範圍約 $0.40$–$0.67$（$w \in [1.5, 2.5]$）；無事件或 TTE $\ge 72$h 為 `None`。`/x` 現在傳入 `event_tte_hours`：`symbol_deep_dive.nearest_event_tte_hours(catalysts)` 取 14 天內**最近一個 TTE $\ge 0$ 且尚未公布**的關鍵事件（財報，或非農、CPI、FOMC、ISM、PCE 等關鍵總經事件）的剩餘小時數，存為 `data["kelly_event_tte_hours"]`；舊版 `/x` 不傳此參數，只有 ×1.4 間接壓低口數，事件折價形同缺席。
- `degraded_haircut`：資料降級縮減（§5.1b），套用時 $0.5$（`_DATA_DEGRADED_HAIRCUT`，**不變**），否則 `None`。

兩者與 IV 彼此獨立；目前只有 `/x`（`symbol_deep_dive.py`）傳入 `event_tte_hours`，`terminal/analysis.py` 等其他呼叫端的傳法不變。

**賣 Put (16Δ) 收合／展開規則**（呈現層，不改 sizing）：
- **賣方前提標記**：IVR（累積期缺失為 `—`、其他缺失或負值 `⚠`、`is_selling_locked_by_ivr()` 為 `❌`、否則 `✅`）；**結算窗一律 `—（未指定到期）`**——`/x` 的 Kelly 以 `現價 × 100` 為每口擔保、沒有指定到期日，無從判定是否落在 DTE ≤ 1 結算窗，故不再給 `✅`；牆淨GEX、局部Γ 沿用原判定；事件：主版面事件非空（≤ 3 天）或 `event_haircut` 有值 → `⚠️`，否則 `✅`。
- **收合**：`contracts == 0`，或任一前提為 `❌` 時，整個賣 Put 區塊只印一行：`⛔ 0 口（{非 ✅、非 — 的前提，如 牆淨GEX❌｜事件⚠️}｜{原因}）`；口數 $> 0$ 但有 `❌` 時以實際口數取代「0 口」並仍以 ⛔ 開頭，且硬警告附在行內：所有含「禁用／fail-closed／暫停／持倉讀取失敗／無擔保上限」的 warnings（`_HARD_WARNING_KEYS`，含「持倉讀取失敗：無擔保上限」與「未設現金儲備：無擔保上限」）以「｜」接在前提標記之後。口數為 0 時的原因依序：warnings 含「禁用／fail-closed／暫停」取第一條；`risk_budget_shares` $\le 0$ → `組合額度已用盡`；`degraded_haircut` 有值 → `降級後額度不足`；否則 `額度不足`。**收合時不印** β 算式、SPY 等值股數、IV 比與「倉位減半」。
- **展開**：口數 $> 0$ 且無 `❌` 時印 `✅ {n} 口（名目≈…，βΔ佔資金 x%）`，子行依序為 `每口: β=… → ≈… 股 SPY 等值`、`賣方前提: IVR… 結算窗—（未指定到期） 牆淨GEX… 局部Γ… 事件…`，有 warnings 才印 `系統風控: …`。`kelly_sizing` 缺失時一行 `— 資料不足`。
- **展開但全局判定阻擋**：`🚦 判定` 是唯一決策出口，當 `verdict.blocked` 為真（⏸ 觀察名單，見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §5.6）時，展開分支的主行改為 `賣 Put (16Δ): ⏸ 上限 {n} 口（全局判定：觀察名單｜名目≈…，βΔ佔資金 x%）`（無名目時不印名目），不打 `✅`；口數與子行不變。收合（⛔）規則優先於本條。現貨擠壓的 `ENTRY` 主行亦有對應的 ⏸ 呈現（見 [`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md) §5.x）。

**不變項（明確聲明）**：`/market`、推播、terminal/analysis 的 Kelly 計算與優先追蹤標章**一律不變**；VIX 階梯、倒 U 形乘數、擔保上限（§5.7）、×0.5 降級與 Vanna 折價公式皆不動，本節只改 `/x` 的單口 Delta 口徑、事件折價是否傳入，以及呈現收合規則。

## 6. 核心程式碼檔案路徑關聯

- **VIX 戰情階梯與分位數配置**:
  - `nexus_core/config.py`: `VIX_LADDER_CONFIG`, `VIX_QUANTILE_BOUNDS`
- **凱利公式核心運算與 NRO 風險優化器**:
  - `nexus_core/market_analysis/risk_engine.py`: `kelly_position_fraction()`, `optimize_position_risk()`（含 `iv_ratio_adjust`，見 §5.8）, `get_macro_modifiers()`
  - `nexus_core/models/quant.py`: `OptimizationResult.event_haircut`／`degraded_haircut`；`nexus_core/cogs/unified_terminal/symbol_deep_dive.py`: `nearest_event_tte_hours()`
  - `nexus_core/market_analysis/risk_engine.py`: `classify_trade_intent()`、`position_delta_sign()`、`is_short_exposure_strategy()`（見 §5.3）
  - `nexus_core/config.py`: `get_short_vix_multiplier()`、`get_vix_sizing_multiplier()`、`TradeIntent`
  - `nexus_core/market_analysis/kelly_priors.py`: `get_win_rate_prior()`、先驗表（見 §4.3）
  - `nexus_core/services/execution_router.py`: `_calculate_kelly_size()`；`nexus_core/models/execution.py`: `MarketCondition.side`
  - `nexus_core/tests/unit/test_short_position_risk.py`、`test_risk_engine.py`、`test_kelly_priors.py`、`test_trade_intent_gates.py`: 意圖分類、Delta 投影、做空乘數與先驗的迴歸鎖定
- **策略層流動性與倉位分配執行**:
  - `nexus_core/market_analysis/strategy/liquidity_risk.py`: lines 234–259
- **下單路由與執行閘門**:
  - `nexus_core/services/trading_service/execution.py`: `_validate_trade_pipeline()` Stage 1
  - `nexus_core/market_analysis/strategy/analyze.py`: VIX 戰情階梯閘門區段
- **使用者風險偏好參數化** (見 §1.4／§4.4／§5.5):
  - `nexus_core/database/migrations/v076_add_risk_appetite.py`: 新增 `user_settings.risk_appetite` 欄位
  - `nexus_core/market_analysis/dynamic_rollover/models.py`: `RiskAppetite(str, Enum)`
  - `nexus_core/market_analysis/dynamic_rollover/constants.py`: `RiskProfile`、`_RISK_PROFILES`、`resolve_risk_profile()`
  - `nexus_core/cogs/settings_ui.py`: `RiskAppetiteSelectView`（比照 `TradingStrategySelectView`）
  - `nexus_core/tests/unit/test_risk_appetite.py`: 查表函式、未知值回退、`DEFENSIVE` 逐位元不變、三消費端 threading 迴歸測試
