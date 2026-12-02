"""Facts from the three datasheets (RTK-1612 v1.6, RTK-DUAL v1.5, LS-125-A) that matter for FIX.
Shown in the GUI's 'Datasheet' tab; numbers are quoted from the documents."""

NOTES = [
    ('最重要：天線增益與供電（需要用三用電表 / 看接法確認，程式量不到）', 'bad', [
        'LS-125-A：LNA 增益 40 ± 2 dB，天線本體增益 < 5.5 dBi，工作電壓 3.0–12 V，工作電流 ≤ 45 mA，接頭 TNC-K，附 5 m TNC→SMA 線。',
        'RTK-1612 RF_IN（pin 11，v1.6）：「主動天線整體增益（含天線增益、SAW、LNA、線損）必須在 16–35 dB」。',
        'RTK-DUAL（第 6 節註 4）：整體增益必須在 15–27 dB。',
        '→ LS-125-A 的 40 dB 本身就超過兩顆的上限。5 m 線在 L1 約損 3 dB（RG-58）到 5 dB（RG-174），'
        '接 RTK-1612 大約 35–37 dB（壓線或超過），接 RTK-DUAL 會超過約 10 dB。'
        '增益太高會讓 RTK 前端飽和，C/N0 看起來不差，但相位雜訊/cycle slip 變多，RTK 不容易 FIX。'
        '可以串一顆可過 DC 的 SMA 衰減器（例如 6–10 dB）來驗證。',
        'RTK-1612 VCC_RF（pin 9）輸出電壓 = VCC，最大輸出電流 30 mA；LS-125-A 最多吃 45 mA。'
        '如果基站天線是由模組 VCC_RF 供電，電流可能不夠，請量天線端電壓。',
        'RTK-DUAL V_ANT 2.9–3.3 V（典型 3.0 V），兩支天線合計最多 90 mA，短路保護約 25 mA；'
        'LS-125-A 最低工作電壓 3.0 V → 如果 ROVER 也用 LS-125-A，電壓在邊緣。',
    ]),
    ('頻段：兩顆 RTK 與天線是相容的', 'ok', [
        'RTK-1612 與 RTK-DUAL 頻段完全相同：GPS/QZSS L1 C/A + L5、GLONASS L1OF、Galileo E1 + E5a、BeiDou B1I + B2a。',
        'LS-125-A 涵蓋 GPS L1/L2/L5、GLONASS L1/L2/L3、BDS B1/B2/B3、Galileo E1/E5a/E5b/E6、QZSS、SBAS、NavIC L5、L-band → L1 + L5 都有。',
        'LS-125-A 內部是 L1 與 L2/L5 兩條各自 SAW-LNA-SAW 的路徑再合併；相位中心誤差 ±2 mm，差分傳播延遲 ≤ 5 ns。',
    ]),
    ('基站 RTK-1612 的 RTCM 與設定', 'info', [
        '$PLSC,MCBASE,1 → 基站模式，輸出 RTCM 3.3：1005、1074、1084、1094、1124（MSM4）。'
        '我們錄到的真實資料還多了 1114（QZSS MSM4），站號 3335。',
        'MCBASE 回 -1 代表「基站座標還沒設定」；$PLSC,GETBASEXYZ 回 0 也代表沒設定（本程式「指令」頁可唯讀查詢）。',
        '$PLSC,SETBASEXYZ 用 WGS-84 ECEF（公尺）。座標錯了 RTK 一樣能 FIX，但位置會整體平移；錯很多會影響解算。',
        '原始資料可以是 MSM4 / MSM5 / MSM7（本程式三種都能解）。',
        '預設 1 Hz；$PLSC,FIXRATE 可設 1/5/10 Hz。注意：從 1 Hz 改到 5 Hz 會把設定重置成出廠值（基站模式、座標都會不見），'
        '而且資料量變 5 倍，LoRa 傳不完。不要在基站改 FIXRATE。',
        'NMEA 預設 1 Hz GGA/GLL/RMC、0.2 Hz GSA/GSV，和 RTCM 走同一條 UART0。RP2040 會把 NMEA 當雜訊丟掉（stat 的 noise=）。'
        '$PLSC,NMEA,0 可關 NMEA、$PLSC,NMEA,FF 打開。',
        'UART0（pin 20/21）是 3.3 V（VIH 2.2–3.6 V）；UART2（pin 18/19）、TIMEPULSE、EN 是 1.8 V。RP2040 只能接 UART0 的 TX。',
        'VCC 3.1–4.5 V（不是 5 V），追蹤時約 65 mA，上電/完整冷啟動瞬間可達 600 mA（20 µs）。',
        'V_BCKP 是系統運作必需；沒有備用電池就接到 VCC。電源異常上升（datasheet 圖）後，要連 V_BCKP 一起重新上電模組才會恢復。',
        'EN 拉低會關掉 hot start（下次冷啟動）；RTK 收斂典型 < 10 秒（3D fix 之後），精度 1 cm + 1 ppm。',
    ]),
    ('ROVER RTK-DUAL', 'info', [
        'RTCM3 可以從 UART0 或 UART1 輸入，不需要任何設定；支援 1005、1074、1084、1094、1114、1124。',
        'UART0 是主要介面（NMEA + RTCM3），115200 8N1。RTK-DUAL-C 版本是 460800、5 Hz UBX（本程式也能解 NAV-PVT/DOP/RELPOSNED/TIMEGPS）。',
        '預設輸出：GGA、RMC、HDT、PLSHD 2 Hz；GSA、GSV 1 Hz。最高 5 Hz（$PLSC,FIXRATE 1/2/5，查詢回「目前,預設,最大」）。',
        'GGA 定位品質：0 無、1 單點、2 差分、4 RTK 固定、5 RTK 浮點、6 推算；第 13 欄是修正資料齡期（秒），第 14 欄是參考站號。',
        'GSV 訊號 ID：GPS/QZSS L1 C/A=1、L5Q=8；GLONASS L1=1；Galileo E1=7、E5a=1；BeiDou B1=1、B2a=4。',
        'GSA 系統 ID：1 GPS（QZSS 的 PRN 193~ 也放在這裡）、2 GLONASS（PRN 65~96）、3 Galileo、4 BeiDou、6 NavIC。',
        'PLSHD：有效旗標（0 無效 / 1 雙天線 / 9 MEMS）、ANT1 衛星數、ANT2 衛星數、天線距離(m)、航向 ANT1→ANT2、仰角。',
        '位置解算用 ANT1（pin 9），ANT2（pin 10）只用來算航向。航向精度：天線距離 0.1 m 2°、0.5 m 0.4°、1 m 0.2°、2 m 0.1°。',
        '$PLSC,UART2,{PLSC,ANTDIST,<mm>} 設天線距離（預設 0 = 不用）；ANTDISTDEV 設容許誤差（mm，最大 255）。',
        'datasheet 表 5.3-9 的 ANTDISTDEV checksum 寫 *09 是錯字，正確是 *23（本程式自動計算）。',
        'VCC 3.1–5.5 V，54 mA；上電瞬間 350 mA（< 200 µs）。接頭上電時若有機械接觸彈跳，模組可能不工作，要把 VCC 和 V_BCKP 都斷電再上電。',
        '$PAIR004/005/006/007 = 熱/溫/冷/完整冷啟動（本程式不會自動送）。',
    ]),
    ('LoRa（RYLR998 透傳韌體）與 RP2040', 'info', [
        '上電或 reset 後 10 秒內才接受 AT 指令；之後所有 UART 資料都直接用 LoRa 發出去。',
        '透傳韌體：SF5–11；BW 7=125k、8=250k、9=500k；CR 1–4；preamble 預設 8。手冊註明 500 kHz 只能用 SF7–SF11。',
        'RTCM LoRa 兩端應為：922 MHz、PARAMETER=5,9,1,12、22 dBm、NETWORKID 18、ADDRESS 0、MODE 0、115200。車上 GS LoRa：923 MHz、SF8、22 dBm，每秒一次 STATUS。',
        'SF5/BW500/CR4/5/preamble 12 時，200 bytes 一包在空中約 28 ms（SF7 約 80 ms）；RP2040 每 200 B 停 95 ms。',
        'ROVER 端 CP2102 的 DTR 接到 RYLR998 reset（DTR=True 是實體 LOW）。本程式開 LoRa 埠時 DTR=False，不會把模組壓在 reset。',
        'RP2040 USB 日誌只有在 USB DTR=True 時才輸出；在 RP2040 埠打字會被送上 LoRa，所以本程式永遠不寫那個埠。',
    ]),
]
