// =============================================================================
// BlackPill RTCM -> RYLR998 LoRa 發送端
//
// 功能概要：
//   1. 從 Linux（RTK 基準站）經 USART1 接收 RTCM3 位元流。
//   2. 逐位元組解析 RTCM3 訊框（0xD3 前導碼 + 10-bit 長度 + CRC-24Q 校驗）。
//   3. 校驗通過的訊框放進環形佇列；佇列滿時丟棄最舊的訊框。
//   4. 透過 USART2 以 AT+SEND 指令把訊框切成 <=240 bytes 的封包送給 RYLR998。
//   5. 每秒經 PA9 輸出一行統計資訊，方便用 USB-TTL 觀察運作狀態。
//
// 整個程式都是非阻塞設計：loop() 每一輪只做有限量的工作，
// 不會因為等待 UART 或 LoRa 回覆而卡住。
// =============================================================================

#include <Arduino.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>

// STM32F401RCT6, STM32 Arduino core 3.0.0.
// Linux TX -> PA10 (USART1 RX). PA9 (USART1 TX) emits 115200 8N1 debug logs.
// For PC debug: PA9 -> USB-TTL RXD, common GND. Do not connect USB-TTL TXD
// to PA10 while the Linux TX is connected there.
// LoRa TXD -> PA3 (USART2 RX); PA2 (USART2 TX) -> LoRa RXD.
// All three boards must share GND. The RYLR998 itself needs 3.3 V power.
// Open this sketch with build_opt.h in the SAME folder: the default 64-byte
// UART RX buffer is too small while an AT+SEND command is written.
// Use MCU PinName values below. Numbers on the board diagram are header
// positions, not Arduino digital pin numbers.
//
// 接線說明：
//   Linux TX  -> PA10（USART1 RX）：接收 RTCM 資料。
//   PA9（USART1 TX）-> USB-TTL RXD：輸出除錯訊息（115200 8N1）。
//     注意：Linux TX 接在 PA10 時，不要再把 USB-TTL 的 TXD 接到 PA10，
//     兩個輸出端互接會打架。
//   LoRa TXD -> PA3（USART2 RX）；PA2（USART2 TX）-> LoRa RXD。
//   三塊板子必須共地；RYLR998 需使用 3.3 V 供電。
//   build_opt.h 必須放在同一資料夾，用來加大 UART 緩衝區，
//   否則預設 64 bytes 的 RX 緩衝區在送 AT+SEND 期間可能溢位。
//   下方腳位使用 MCU 的 PinName（PA_10 等），不是板子絲印上的排針編號。

// 編譯期檢查：確認 Arduino IDE 選的是 F401RC 開發板設定。
#if !defined(STM32F401xC)
#error "Select Generic STM32F4 series / Generic F401RCTx for STM32F401RCT6"
#endif

// USART1：RX 收 Linux 的 RTCM，TX 兼作除錯輸出。
Uart LinuxPort(PA_10, PA_9);  // RX, TX
// USART2：與 RYLR998 LoRa 模組以 AT 指令溝通。
Uart LoraPort(PA_3, PA_2);    // RX, TX

// ----------------------------- 參數設定 -------------------------------------
static constexpr uint32_t UART_BAUD = 115200;        // 兩個 UART 共用的鮑率
static constexpr uint16_t LOCAL_ADDRESS = 69;        // 本機（發送端）LoRa 位址
static constexpr uint16_t DEST_ADDRESS = 67;         // 接收端 LoRa 位址
static constexpr uint16_t MAX_RTCM_FRAME = 1029; // 3 header + 1023 data + 3 CRC
static constexpr uint16_t MAX_RADIO_PAYLOAD = 240;   // RYLR998 單次 AT+SEND 上限
static constexpr uint8_t FRAME_QUEUE_CAPACITY = 8;   // RTCM 訊框佇列容量
static constexpr uint32_t REPLY_TIMEOUT_MS = 3000;   // 等待模組回覆的逾時
static constexpr uint32_t BOOT_RETRY_MS = 1000;      // 開機送 AT 的重試間隔
static constexpr uint8_t MAX_BOOT_ATTEMPTS = 10;     // 開機 AT 最多嘗試次數
static constexpr uint32_t PACKET_GAP_MS = 10;        // 兩個 LoRa 封包間的間隔
static constexpr uint32_t RTCM_PARTIAL_TIMEOUT_MS = 3000; // 半包資料多久沒更新就丟棄
static constexpr uint32_t DEBUG_REPORT_MS = 1000;    // 統計報告輸出週期
static constexpr uint8_t DEBUG_SAMPLE_BYTES = 12;    // 除錯時印出的原始位元組數
static constexpr uint8_t DEBUG_FRAME_LINES_PER_REPORT = 4; // 每週期最多印幾行訊框資訊
static constexpr uint8_t DEBUG_QUEUE_CAPACITY = 8;   // 除錯訊息佇列行數
// GPIO functions take Arduino digital pin numbers, so convert PC_13 here.
// 板載 LED 為低電位點亮。
static const pin_size_t LED_PIN = pinNametoDigitalPin(PC_13); // Active low.

// 一個完整的 RTCM3 訊框（含 3 bytes 標頭與 3 bytes CRC）。
struct RtcmFrame {
  uint16_t length;
  uint8_t bytes[MAX_RTCM_FRAME];
};

// ----------------------------- 發送佇列 -------------------------------------
// 環形佇列：queueHead 指向最舊的訊框，queueCount 為目前數量。
static RtcmFrame frameQueue[FRAME_QUEUE_CAPACITY];
static uint8_t queueHead = 0;
static uint8_t queueCount = 0;
// 正在發送中的訊框（從佇列複製出來，可能分成多個 LoRa 封包送出）。
static RtcmFrame activeFrame;
static bool activeFrameValid = false;
static uint16_t activeOffset = 0;     // 已被模組確認送出的位元組數
static uint16_t inFlightLength = 0;   // 目前這包已送出、等待 +OK 的長度

// ----------------------------- RTCM 解析 ------------------------------------
// 從 Linux 收到但尚未組成完整訊框的資料。
static uint8_t parseBuffer[MAX_RTCM_FRAME];
static uint16_t parseLength = 0;
static uint32_t lastRtcmByteMs = 0;   // 最後一次收到 Linux 位元組的時間

// ----------------------------- 統計計數器 -----------------------------------
static uint32_t validFrames = 0;          // CRC 正確的訊框數
static uint32_t badCrcFrames = 0;         // CRC 錯誤的訊框數
static uint32_t droppedFrames = 0;        // 佇列滿被丟棄的訊框數
static uint32_t packetsAccepted = 0;      // LoRa 模組回 +OK 的封包數
static uint32_t linuxBytes = 0;           // 從 Linux 收到的總位元組數
static uint32_t discardedInputBytes = 0;  // 不屬於任何訊框而被丟掉的位元組（雜訊）
static uint32_t partialResets = 0;        // 半包逾時被清除的次數
static uint32_t parseOverflows = 0;       // 解析緩衝區溢位次數
static uint32_t debugSkippedLines = 0;    // 除錯佇列滿或訊息過長而略過的行數

// ----------------------------- 除錯輸出 -------------------------------------
// 一行待輸出的除錯訊息（已含 \r\n）。
struct DebugLine {
  uint16_t length;
  char bytes[254];
};
// 除錯訊息環形佇列；debugOffset 為目前這行已寫出的位置。
static DebugLine debugQueue[DEBUG_QUEUE_CAPACITY];
static uint8_t debugHead = 0;
static uint8_t debugCount = 0;
static uint16_t debugOffset = 0;
// 每個報告週期內收到的前幾個原始位元組，用來檢查 Linux 端送來的是否為 RTCM。
static uint8_t inputSample[DEBUG_SAMPLE_BYTES];
static uint8_t inputSampleLength = 0;
static uint8_t frameLinesThisReport = 0;
// 上次報告時的計數值，用來計算「本週期」的增量。
static uint32_t lastDebugReportMs = 0;
static uint32_t lastReportedLinuxBytes = 0;
static uint32_t lastReportedValidFrames = 0;
static uint32_t lastReportedBadCrcFrames = 0;
static uint32_t lastReportedDiscardedBytes = 0;
static uint32_t lastReportedPartialResets = 0;

// ----------------------------- LoRa 狀態機 ----------------------------------
// 開機流程：WAIT_AT -> WAIT_ADDRESS -> (WAIT_SET_ADDRESS) -> RADIO_READY
// 發送流程：RADIO_READY -> WAIT_SEND -> RADIO_READY ...
// 任一步出錯或逾時則進入 RADIO_FAULT（LED 快閃，需重新上電）。
enum RadioState : uint8_t {
  WAIT_AT,           // 已送 AT，等待 +OK
  WAIT_ADDRESS,      // 已送 AT+ADDRESS?，等待 +ADDRESS=
  WAIT_SET_ADDRESS,  // 已送 AT+ADDRESS=69，等待 +OK
  RADIO_READY,       // 閒置，可以送下一包
  WAIT_SEND,         // 已送 AT+SEND，等待 +OK
  RADIO_FAULT        // 故障，停止一切發送
};

static RadioState radioState = WAIT_AT;
static uint32_t commandStartedMs = 0;   // 最近一個指令送出的時間（判斷逾時）
static uint32_t nextPacketAtMs = 0;     // 下一包最早可送出的時間
static uint8_t bootAttempts = 0;        // 已送出 AT 的次數
// 從 LoRa 模組收到的一行回覆（以 \n 結尾）。
static char radioLine[48];
static uint8_t radioLineLength = 0;
static bool radioLineOverflow = false;  // 該行過長時整行忽略
static uint32_t ledPulseUntilMs = 0;    // LED 閃一下的結束時間
static const char *radioFaultReason = "-";

// 狀態列舉轉字串，供除錯訊息使用。
static const char *radioStateName(RadioState state) {
  switch (state) {
    case WAIT_AT: return "WAIT_AT";
    case WAIT_ADDRESS: return "WAIT_ADDRESS";
    case WAIT_SET_ADDRESS: return "WAIT_SET_ADDRESS";
    case RADIO_READY: return "READY";
    case WAIT_SEND: return "WAIT_SEND";
    case RADIO_FAULT: return "FAULT";
  }
  return "UNKNOWN";
}

// Queue complete lines; pumpDebug sends them in chunks that fit even the
// STM32 core's default 64-byte TX buffer. Never wait for debug UART space.
// 類似 printf：把格式化後的訊息加上 \r\n 放進除錯佇列。
// 佇列已滿或訊息過長時直接略過並計數，絕不阻塞主迴圈。
static void debugf(const char *format, ...) {
  if (debugCount == DEBUG_QUEUE_CAPACITY) {
    ++debugSkippedLines;
    return;
  }
  // 取得佇列尾端的空位。
  DebugLine &line = debugQueue[(debugHead + debugCount) % DEBUG_QUEUE_CAPACITY];
  va_list args;
  va_start(args, format);
  // 預留 2 bytes 給 \r\n。
  const int length = vsnprintf(line.bytes, sizeof(line.bytes) - 2, format, args);
  va_end(args);
  if (length < 0 || length >= static_cast<int>(sizeof(line.bytes) - 2)) {
    ++debugSkippedLines;
    return;
  }
  line.bytes[length] = '\r';
  line.bytes[length + 1] = '\n';
  line.length = static_cast<uint16_t>(length + 2);
  ++debugCount;
}

// 每次 loop 呼叫一次：只寫入 TX 緩衝區目前有空間的量，
// 一行沒寫完就記住 debugOffset，下一輪再繼續。
static void pumpDebug() {
  if (!debugCount) {
    return;
  }
  const int freeBytes = LinuxPort.availableForWrite();
  if (freeBytes <= 0) {
    return;
  }
  DebugLine &line = debugQueue[debugHead];
  const size_t remaining = line.length - debugOffset;
  const size_t chunk = remaining < static_cast<size_t>(freeBytes)
                           ? remaining : static_cast<size_t>(freeBytes);
  debugOffset += LinuxPort.write(
      reinterpret_cast<const uint8_t *>(line.bytes + debugOffset), chunk);
  // 整行寫完，移到下一行。
  if (debugOffset == line.length) {
    debugHead = (debugHead + 1) % DEBUG_QUEUE_CAPACITY;
    --debugCount;
    debugOffset = 0;
  }
}

// 印出一個訊框的摘要：CRC 結果、RTCM 訊息類型、長度與前幾個位元組。
// 每個報告週期最多印 DEBUG_FRAME_LINES_PER_REPORT 行，避免洗版。
static void logFrame(const uint8_t *bytes, uint16_t length, bool valid) {
  if (frameLinesThisReport >= DEBUG_FRAME_LINES_PER_REPORT) {
    return;
  }
  ++frameLinesThisReport;
  // 轉成 "D3 00 13 ..." 形式的十六進位字串。
  char hex[DEBUG_SAMPLE_BYTES * 3];
  size_t used = 0;
  const uint8_t count = length < DEBUG_SAMPLE_BYTES ? length : DEBUG_SAMPLE_BYTES;
  for (uint8_t i = 0; i < count; ++i) {
    used += snprintf(hex + used, sizeof(hex) - used, "%s%02X",
                     i ? " " : "", bytes[i]);
  }
  hex[used] = '\0';
  // RTCM 訊息類型為資料區的前 12 bits（byte 3 全部 + byte 4 高 4 bits），
  // 例如 1005、1074、1124 等。
  const unsigned type = length >= 8 ?
      (static_cast<unsigned>(bytes[3]) << 4) | (bytes[4] >> 4) : 0;
  debugf("BP frame CRC=%s type=%u bytes=%u head=%s",
         valid ? "OK" : "BAD", type, static_cast<unsigned>(length), hex);
}

// 進入故障狀態並記錄原因；之後 loop 不再發送任何封包。
static void faultRadio(const char *reason) {
  const RadioState previous = radioState;
  radioState = RADIO_FAULT;
  radioFaultReason = reason;
  debugf("BP fault reason=%s previous=%s", reason, radioStateName(previous));
}

// 每 DEBUG_REPORT_MS 輸出一行統計，欄位意義：
//   rxB   本週期從 Linux 收到的位元組數
//   ok    本週期 CRC 正確的訊框數
//   bad   本週期 CRC 錯誤的訊框數
//   noise 本週期丟棄的非訊框位元組數
//   part  本週期半包逾時次數
//   ov    解析緩衝區溢位累計次數
//   q     目前佇列中等待發送的訊框數
//   drop  因佇列滿而丟棄的累計訊框數
//   sent  LoRa 模組回 +OK 的累計封包數
//   radio 目前狀態機狀態；fault 故障原因
//   raw   本週期收到的前幾個原始位元組
//   skipped 被略過的除錯訊息累計行數
static void reportDiagnostics(uint32_t now) {
  if ((uint32_t)(now - lastDebugReportMs) < DEBUG_REPORT_MS) {
    return;
  }
  char hex[DEBUG_SAMPLE_BYTES * 3];
  size_t used = 0;
  for (uint8_t i = 0; i < inputSampleLength; ++i) {
    used += snprintf(hex + used, sizeof(hex) - used, "%s%02X",
                     i ? " " : "", inputSample[i]);
  }
  hex[used] = '\0';
  debugf("BP stat rxB=%lu ok=%lu bad=%lu noise=%lu part=%lu ov=%lu q=%u drop=%lu sent=%lu radio=%s fault=%s raw=%s skipped=%lu",
         static_cast<unsigned long>(linuxBytes - lastReportedLinuxBytes),
         static_cast<unsigned long>(validFrames - lastReportedValidFrames),
         static_cast<unsigned long>(badCrcFrames - lastReportedBadCrcFrames),
         static_cast<unsigned long>(discardedInputBytes - lastReportedDiscardedBytes),
         static_cast<unsigned long>(partialResets - lastReportedPartialResets),
         static_cast<unsigned long>(parseOverflows),
         static_cast<unsigned>(queueCount),
         static_cast<unsigned long>(droppedFrames),
         static_cast<unsigned long>(packetsAccepted),
         radioStateName(radioState), radioFaultReason,
         inputSampleLength ? hex : "-",
         static_cast<unsigned long>(debugSkippedLines));
  // 記下本次數值，下一週期用來算增量；並重置每週期的取樣。
  lastReportedLinuxBytes = linuxBytes;
  lastReportedValidFrames = validFrames;
  lastReportedBadCrcFrames = badCrcFrames;
  lastReportedDiscardedBytes = discardedInputBytes;
  lastReportedPartialResets = partialResets;
  inputSampleLength = 0;
  frameLinesThisReport = 0;
  lastDebugReportMs = now;
}

// RTCM3 使用的 CRC-24Q（多項式 0x1864CFB，初始值 0），逐位元計算。
static uint32_t crc24q(const uint8_t *data, uint16_t length) {
  uint32_t crc = 0;
  for (uint16_t i = 0; i < length; ++i) {
    crc ^= static_cast<uint32_t>(data[i]) << 16;
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc <<= 1;
      if (crc & 0x1000000UL) {
        crc ^= 0x1864CFBUL;
      }
    }
  }
  return crc & 0xFFFFFFUL;
}

// 把校驗通過的訊框複製進發送佇列。
static void enqueueFrame(const uint8_t *bytes, uint16_t length) {
  if (queueCount == FRAME_QUEUE_CAPACITY) {
    // An old correction is less useful than a new one when the radio is slow.
    // 佇列已滿：丟掉最舊的一筆，讓位給最新的修正資料。
    queueHead = (queueHead + 1) % FRAME_QUEUE_CAPACITY;
    --queueCount;
    ++droppedFrames;
  }
  const uint8_t tail = (queueHead + queueCount) % FRAME_QUEUE_CAPACITY;
  frameQueue[tail].length = length;
  memcpy(frameQueue[tail].bytes, bytes, length);
  ++queueCount;
}

// 丟掉 parseBuffer 開頭的位元組，直到下一個 0xD3 前導碼（從 index 1 開始找），
// 用於重新同步。找不到就整個緩衝區清空。
static void discardUntilNextPreamble() {
  uint16_t next = 1;
  while (next < parseLength && parseBuffer[next] != 0xD3) {
    ++next;
  }
  if (next < parseLength) {
    discardedInputBytes += next;
    parseLength -= next;
    memmove(parseBuffer, parseBuffer + next, parseLength);
  } else {
    discardedInputBytes += parseLength;
    parseLength = 0;
  }
}

// 從 parseBuffer 中盡量解析出完整的 RTCM3 訊框。
// RTCM3 訊框格式：
//   byte 0      : 0xD3 前導碼
//   byte 1~2    : 高 6 bits 保留（須為 0），低 10 bits 為資料長度 N
//   byte 3~N+2  : 資料
//   最後 3 bytes: CRC-24Q
// 資料不足時直接 return，等更多位元組進來再繼續。
static void parseAvailableRtcm() {
  while (parseLength) {
    // 開頭不是前導碼：跳到下一個 0xD3。
    if (parseBuffer[0] != 0xD3) {
      discardUntilNextPreamble();
      continue;
    }
    // 還沒收齊 3 bytes 標頭。
    if (parseLength < 3) {
      return;
    }
    // 保留位元不為 0，代表這個 0xD3 不是真正的訊框開頭。
    if ((parseBuffer[1] & 0xFC) != 0) {
      discardUntilNextPreamble();
      continue;
    }
    const uint16_t payloadLength =
        (static_cast<uint16_t>(parseBuffer[1] & 0x03) << 8) | parseBuffer[2];
    // 完整訊框長度 = 3 bytes 標頭 + 資料 + 3 bytes CRC。
    const uint16_t frameLength = payloadLength + 6;
    if (parseLength < frameLength) {
      return;
    }
    const uint32_t receivedCrc =
        (static_cast<uint32_t>(parseBuffer[frameLength - 3]) << 16) |
        (static_cast<uint32_t>(parseBuffer[frameLength - 2]) << 8) |
        parseBuffer[frameLength - 1];
    if (crc24q(parseBuffer, frameLength - 3) == receivedCrc) {
      // CRC 正確：放入發送佇列，並把這個訊框從緩衝區移除。
      logFrame(parseBuffer, frameLength, true);
      enqueueFrame(parseBuffer, frameLength);
      ++validFrames;
      parseLength -= frameLength;
      if (parseLength) {
        memmove(parseBuffer, parseBuffer + frameLength, parseLength);
      }
    } else {
      // CRC 錯誤：可能是假的 0xD3，只丟掉到下一個前導碼為止，
      // 避免把後面真正的訊框一起丟掉。
      logFrame(parseBuffer, frameLength, false);
      ++badCrcFrames;
      discardUntilNextPreamble();
    }
  }
}

// 從 Linux UART 讀取 RTCM 位元組並送入解析器。
static void pollLinux() {
  // Bounded work keeps LoRa replies responsive even during a busy RTCM stream.
  // 每輪最多處理 512 bytes，避免資料量大時占住主迴圈、延誤處理 LoRa 回覆。
  for (uint16_t i = 0; i < 512 && LinuxPort.available() > 0; ++i) {
    const int value = LinuxPort.read();
    if (value < 0) {
      break;
    }
    const uint32_t now = millis();
    ++linuxBytes;
    // 收集本週期前幾個原始位元組，供統計報告顯示。
    if (inputSampleLength < DEBUG_SAMPLE_BYTES) {
      inputSample[inputSampleLength++] = static_cast<uint8_t>(value);
    }
    // 若上一筆半包資料太久沒有後續，視為斷掉的訊框，直接清掉。
    if (parseLength && (uint32_t)(now - lastRtcmByteMs) > RTCM_PARTIAL_TIMEOUT_MS) {
      parseLength = 0;
      ++partialResets;
    }
    lastRtcmByteMs = now;
    if (parseLength < MAX_RTCM_FRAME) {
      parseBuffer[parseLength++] = static_cast<uint8_t>(value);
      parseAvailableRtcm();
    } else {
      // 理論上不會發生（解析器會即時消化），保險起見清空重來。
      parseLength = 0;
      ++parseOverflows;
    }
  }
}

// 把資料完整寫入 LoRa UART；寫不進去就判定故障。
static bool writeRadio(const uint8_t *bytes, size_t length) {
  size_t written = 0;
  while (written < length) {
    const size_t count = LoraPort.write(bytes + written, length - written);
    if (count == 0) {
      faultRadio("radio UART write failed");
      return false;
    }
    written += count;
  }
  return true;
}

// 送出一個不帶資料的 AT 指令（自動加 \r\n），並切換到對應的等待狀態。
static void sendSimpleCommand(const char *command, RadioState nextState) {
  if (!writeRadio(reinterpret_cast<const uint8_t *>(command), strlen(command)) ||
      !writeRadio(reinterpret_cast<const uint8_t *>("\r\n"), 2)) {
    return;
  }
  LoraPort.flush();  // 等待資料真正送出後才開始計時逾時
  radioState = nextState;
  commandStartedMs = millis();
  debugf("BP radio tx=%s state=%s", command, radioStateName(nextState));
}

// 開機時送 AT 確認模組有回應，並累計嘗試次數。
static void sendAT() {
  ++bootAttempts;
  sendSimpleCommand("AT", WAIT_AT);
}

// 處理 LoRa 模組回傳的一行文字，依目前狀態推進狀態機。
static void handleRadioLine(const char *line) {
  // 只記錄與指令相關的回覆，其他（如 +RCV）忽略不印。
  if (strncmp(line, "+OK", 3) == 0 || strncmp(line, "+ADDRESS=", 9) == 0 ||
      strncmp(line, "+ERR", 4) == 0) {
    debugf("BP radio rx=%s state=%s", line, radioStateName(radioState));
  }
  // 模組回報錯誤：直接進故障狀態，不再送新指令。
  if (strncmp(line, "+ERR", 4) == 0) {
    faultRadio("module +ERR"); // Do not overlap a rejected or uncertain command.
    return;
  }
  // AT 有回應 -> 查詢目前位址。
  if (radioState == WAIT_AT && strcmp(line, "+OK") == 0) {
    sendSimpleCommand("AT+ADDRESS?", WAIT_ADDRESS);
    return;
  }
  // 收到目前位址：不是 69 就設定成 69，否則直接就緒。
  if (radioState == WAIT_ADDRESS && strncmp(line, "+ADDRESS=", 9) == 0) {
    char *end = nullptr;
    const unsigned long address = strtoul(line + 9, &end, 10);
    if (end == line + 9 || *end != '\0' || address > 65535UL) {
      faultRadio("invalid address reply");
    } else if (address != LOCAL_ADDRESS) {
      sendSimpleCommand("AT+ADDRESS=69", WAIT_SET_ADDRESS);
    } else {
      radioState = RADIO_READY;
    }
    return;
  }
  // 位址設定完成 -> 就緒。
  if (radioState == WAIT_SET_ADDRESS && strcmp(line, "+OK") == 0) {
    radioState = RADIO_READY;
    return;
  }
  // AT+SEND 被模組接受：推進發送進度，並安排下一包的發送時間。
  if (radioState == WAIT_SEND && strcmp(line, "+OK") == 0) {
    activeOffset += inFlightLength;
    inFlightLength = 0;
    ++packetsAccepted;
    ledPulseUntilMs = millis() + 35;  // LED 閃一下表示送出一包
    // 整個訊框都送完了，下次從佇列取新的。
    if (activeOffset >= activeFrame.length) {
      activeFrameValid = false;
    }
    nextPacketAtMs = millis() + PACKET_GAP_MS;
    radioState = RADIO_READY;
  }
}

// 從 LoRa UART 讀取回覆，組成以 \n 結尾的一行後交給 handleRadioLine。
static void pollRadio() {
  // 每輪最多處理 128 bytes，保持主迴圈反應速度。
  for (uint16_t i = 0; i < 128 && LoraPort.available() > 0; ++i) {
    const int value = LoraPort.read();
    if (value < 0) {
      break;
    }
    if (value == '\n') {
      // 一行結束；過長的行整行丟棄，不做處理。
      if (!radioLineOverflow) {
        radioLine[radioLineLength] = '\0';
        handleRadioLine(radioLine);
      }
      radioLineLength = 0;
      radioLineOverflow = false;
    } else if (value != '\r' && !radioLineOverflow) {
      // 忽略 \r；保留 1 byte 給結尾的 '\0'。
      if (static_cast<size_t>(radioLineLength + 1) < sizeof(radioLine)) {
        radioLine[radioLineLength++] = static_cast<char>(value);
      } else {
        radioLineOverflow = true;
      }
    }
  }
}

// 送出下一個 LoRa 封包：
//   1. 若目前沒有發送中的訊框，就從佇列取出最舊的一筆。
//   2. 從 activeOffset 開始取最多 240 bytes。
//   3. 以 "AT+SEND=<目的位址>,<長度>,<資料>\r\n" 格式寫給模組。
// 送出後進入 WAIT_SEND，等模組回 +OK 才推進 activeOffset。
static void sendNextChunk() {
  if (!activeFrameValid) {
    if (queueCount == 0) {
      return;  // 沒有資料要送
    }
    activeFrame.length = frameQueue[queueHead].length;
    memcpy(activeFrame.bytes, frameQueue[queueHead].bytes, activeFrame.length);
    queueHead = (queueHead + 1) % FRAME_QUEUE_CAPACITY;
    --queueCount;
    activeOffset = 0;
    activeFrameValid = true;
  }

  // 本次封包長度：剩餘長度與 240 取較小者。
  const uint16_t remaining = activeFrame.length - activeOffset;
  inFlightLength = remaining > MAX_RADIO_PAYLOAD ? MAX_RADIO_PAYLOAD : remaining;
  char header[24];
  const int headerLength = snprintf(header, sizeof(header), "AT+SEND=%u,%u,",
                                    static_cast<unsigned>(DEST_ADDRESS),
                                    static_cast<unsigned>(inFlightLength));
  if (headerLength <= 0 || headerLength >= static_cast<int>(sizeof(header))) {
    faultRadio("send header format failed");
    return;
  }
  // 依序寫入：指令標頭、RTCM 二進位資料、結尾 \r\n。
  if (!writeRadio(reinterpret_cast<const uint8_t *>(header), headerLength) ||
      !writeRadio(activeFrame.bytes + activeOffset, inFlightLength) ||
      !writeRadio(reinterpret_cast<const uint8_t *>("\r\n"), 2)) {
    return;  }
  LoraPort.flush();
  radioState = WAIT_SEND;
  commandStartedMs = millis();
  debugf("BP send to=%u bytes=%u offset=%u", static_cast<unsigned>(DEST_ADDRESS),
         static_cast<unsigned>(inFlightLength), static_cast<unsigned>(activeOffset));
}

// LED 狀態指示（低電位點亮）：
//   故障時：每 100 ms 切換一次（快閃）。
//   正常時：每送出一包亮 35 ms，其餘時間熄滅。
static void updateLed(uint32_t now) {
  if (radioState == RADIO_FAULT) {
    digitalWrite(LED_PIN, ((now / 100) & 1) ? HIGH : LOW);
  } else {
    digitalWrite(LED_PIN, (int32_t)(ledPulseUntilMs - now) > 0 ? LOW : HIGH);
  }
}

void setup() {
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, HIGH);  // 先熄滅 LED
  LinuxPort.begin(UART_BAUD, SERIAL_8N1);
  LoraPort.begin(UART_BAUD, SERIAL_8N1);
  lastDebugReportMs = millis();
  debugf("BP boot Linux=PA10/PA9 LoRa=PA3/PA2 baud=%lu",
         static_cast<unsigned long>(UART_BAUD));
  // 清掉模組開機時可能送出的雜訊或殘留訊息。
  while (LoraPort.available() > 0) {
    LoraPort.read();
  }
  // 開始 LoRa 初始化流程。
  sendAT();
}

void loop() {
  // 1. 讀取輸入：Linux 的 RTCM 資料與 LoRa 模組的回覆。
  pollLinux();
  pollRadio();


  // 2. 即使 Linux 停止送資料，也要清除逾時的半包
  //    （pollLinux 只在有新位元組時才檢查）。
  const uint32_t now = millis();
  if (parseLength && (uint32_t)(now - lastRtcmByteMs) > RTCM_PARTIAL_TIMEOUT_MS) {
    parseLength = 0;
    ++partialResets;
  }
  // 3. 逾時處理：
  //    開機 AT 沒回應就每秒重試，超過次數則故障；
  //    其他等待狀態超過 REPLY_TIMEOUT_MS 沒回覆也判定故障。
  if (radioState == WAIT_AT && (uint32_t)(now - commandStartedMs) > BOOT_RETRY_MS) {
    if (bootAttempts < MAX_BOOT_ATTEMPTS) {
      sendAT();
    } else {
      faultRadio("AT boot retries exhausted");
    }
  } else if ((radioState == WAIT_ADDRESS || radioState == WAIT_SET_ADDRESS ||
              radioState == WAIT_SEND) &&
             (uint32_t)(now - commandStartedMs) > REPLY_TIMEOUT_MS) {
    faultRadio(radioState == WAIT_SEND ? "AT+SEND reply timeout" :
               "radio setup reply timeout");
  }

  // 4. 模組閒置且已過封包間隔，就送下一包。
  if (radioState == RADIO_READY && (int32_t)(now - nextPacketAtMs) >= 0) {
    sendNextChunk();
  }
  // 5. 更新 LED、產生統計報告、把除錯訊息逐步寫出。
  updateLed(now);
  reportDiagnostics(now);
  pumpDebug();
}
