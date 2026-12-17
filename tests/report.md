# Kiểm thử mô phỏng Realtime Translate (`tests/report.md`)

> Dữ liệu tổng hợp và trạng thái giả lập. Các chỉ số dưới đây không phải phép đo độ trễ API, chất lượng ASR, hoặc khả năng tách âm trên video thực tế.
> Kết quả zero Discord của mô phỏng chỉ kiểm tra bộ lọc mức âm; không chứng minh hệ thống loopback tách được hai nguồn phát đồng thời.

- **Trạng thái tổng thể:** **ĐẠT (PASS)**
- **Thời gian chạy:** `2026-11-10 01:12:31`

## 1. Bảng Chỉ Số Đo Lường vs Ngưỡng Bắt Buộc (`SKILL.md` Mục 6.5)

| Chỉ số | Giá trị đo được | Ngưỡng yêu cầu | Kết quả |
| :--- | :---: | :---: | :---: |
| `first_partial_latency` (Bản dịch tạm đầu tiên) | `0.7s` | `< 0.8s` | ✅ PASS |
| `commit_latency` (Bản dịch hoàn chỉnh) | `0.75s` | `< 1.5s` | ✅ PASS |
| `sync_error` (Độ lệch đồng bộ phụ đề) | `200.0 ms` | `< 300.0 ms` | ✅ PASS |
| Số câu cũ lọt sau khi tua (`seek`) | `0` | `= 0` | ✅ PASS |
| Số frame âm thanh `Discord.exe` lọt vào | `0` | `= 0` | ✅ PASS |
| Số bình luận bay (Danmaku / Watermark) nhận nhầm | `0` | `= 0` | ✅ PASS |
| Tần suất gọi Audio API trung bình | `8 req/phút` | `<= 15 req/phút` | ✅ PASS |

## 2. Chi tiết từng kịch bản mô phỏng

### `bilibili_cc_seek` — ✅ PASS
```json
{
  "id": "bilibili_cc_seek",
  "passed": true,
  "stale_cues_after_seek": 0,
  "max_sync_error_ms": 200.0,
  "emitted_count": 2,
  "audio_requests": 0
}
```

### `douyin_hardsub_danmaku` — ✅ PASS
```json
{
  "id": "douyin_hardsub_danmaku",
  "passed": true,
  "emitted": [
    "卧槽这也太厉害了吧",
    "别忘了点赞关注哦"
  ],
  "danmaku_leaked": 0,
  "audio_requests": 0
}
```

### `speech_cut_sentence` — ✅ PASS
```json
{
  "id": "speech_cut_sentence",
  "passed": true,
  "first_partial_latency_s": 0.7,
  "commit_latency_s": 0.75,
  "partials_count": 1,
  "finals_count": 1,
  "audio_requests_per_min": 8
}
```

### `bgm_and_singing` — ✅ PASS
```json
{
  "id": "bgm_and_singing",
  "passed": true,
  "bgm_classification": "music",
  "hallucination_blocked": true,
  "audio_requests": 0
}
```

### `discord_crosstalk` — ✅ PASS
```json
{
  "id": "discord_crosstalk",
  "passed": true,
  "discord_leaked_frames": 0,
  "blocked_frames": 20
}
```
