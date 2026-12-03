# Keeping `ly_courses` in sync with the admin timetable import

## Flow

```
Admin FE ── POST /api/admin/schedules/import (Excel) ──▶ User Service
  User Service ── POST /process/classes ──▶ data-processor  (returns CSV with Vietnamese headers)
  User Service: delete all MySQL `schedules`, save one row per CSV line
  User Service ── POST /internal/classes/import {"classes": [Schedule...]} ──▶ Scheduling Service
  Scheduling Service: map rows → Mongo docs, write a staging collection,
                      renameCollection(staging → ly_courses, dropTarget=True)
```

- Code: `app/service/class_sync.py`, `app/api/internal_api.py` (this repo);
  `ClassSyncService` and `ScheduleImportService` (User Service).
- The whole import is one MySQL transaction (`rollbackFor = Exception.class`). If the sync call fails
  (scheduler down, non-2xx, `imported` ≠ number of rows), the MySQL changes roll back and the admin
  gets `Import failed: …`. MySQL and Mongo keep the previous timetable.
- The Mongo swap is atomic: until the rename, `/api/v2/schedule` keeps reading the old collection.
  If anything fails before the rename, the staging collection is dropped and `ly_courses` is untouched.
- An empty `classes` list returns 400 and leaves the collection alone, so an empty or broken file
  cannot wipe the collection.
- `/internal/**` is not routed by the API Gateway. There is no auth, same as the other services.
- User Service skips the sync (and logs a warning) when `scheduler.service.url` /
  `SCHEDULER_SERVICE_URL` is empty. Compose sets it to the Scheduling Service on port 8001
  (compose service `scheduling-service`; it was `nsga-ii-service` before the text pipeline moved in).
- `CLASSES_COLLECTION` (env, default `ly_courses`) picks the collection for every API in this
  service, including the import. Use a throwaway name to test without touching real data.
- Measured on the full stack (1640 rows, Atlas) when the import still computed CPU embeddings: about
  12 s per import through the gateway (120 s allowed for the import route). Without embeddings it is
  mostly the Atlas write.

`database/embedding/embedding_data.py` is still a separate offline path that wipes the collection
and reloads `data/input/Final_Dataset.xlsx` (it still writes MiniLM embeddings and needs
`sentence-transformers` installed by hand). After the admin import exists, use it only to restore
the old dataset.

## Field mapping

Verified against the data: the current `ly_courses` (1638 docs) is exactly
`process_classes(validation/data/input/daotao.xlsx)` mapped as below (0 rows differ on any field).
After a round trip through MySQL, the only change is that leading or trailing whitespace is trimmed
(for example `room: " Sân điền kinh"` → `"Sân điền kinh"`). `class_room()` already strips it, so
scheduling is unchanged.

| CSV header (data-processor) | MySQL `schedules` column / `Schedule` field | Mongo field | Notes |
|---|---|---|---|
| Tên học phần | `course_name` / `courseName` | `course_name` | required; a row without it → 400 |
| Lớp | `class_number` / `classNumber` (INT) | `class_index` | int or `null` (GDTC rows without `-NN`, "Đề án" rows). Old docs stored float/NaN; `class_group_number()` reads both |
| Ngôn ngữ | `language` | `language` | `Tiếng Việt` / `Tiếng Anh` |
| Chuyên ngành | `major` | `field` | e.g. `IT`, `BA`; empty → `null` |
| Lớp theo học | `class_group` / `classGroup` | `class_in_progress` | e.g. `GBA, BA`; not used by the scheduler |
| Chủ đề phụ | `subtopic` | `sub_topic` | used in course lookup (`course_name` + `sub_topic`) |
| Giảng viên | `instructor` | `teacher` | kept as is, including placeholders such as `Khoa.KTS _TMĐT` |
| Thứ | `day_of_week` / `dayOfWeek` | `day` | `Thứ Hai` … `Thứ Bảy`; `Thứ _` (unknown) and empty are kept / `null`. `class_day_code()` maps them to `T2…T7` / `None` |
| Tiết | `periods` (TEXT, e.g. `"[1, 2, 3]"`) | `periods` (array of int) | parsed from `"[1, 2]"`, `"1,2"`, `"1->3"` or a list; empty or invalid → `[]` (class has no schedule) |
| Khu vực | `location` | `area` | `K`, `V`, plus unknown markers `Khác`, `Chưa xếp phòng`, `-`, `(Chọn)`, kept as is |
| Số phòng | `room_number` / `roomNumber` | `room` | e.g. `A107`; `_` kept |
| Tuần học | `weeks` | `Tuần học` | the old loader kept this Vietnamese key; not used by the scheduler |
| Sỉ số | `capacity` (INT) | `class_size` | int or `null` |
| — | — | ~~`embedding`~~ | no longer written: the MiniLM model was removed from the service and nothing read the vectors. Old docs from `embedding_data.py` may still have it; the scheduler excludes it from every read |

Empty strings become `null`. Old docs used NaN, and `_clean_text()` treats both the same way.
The endpoint also accepts the Mongo field names or the CSV headers (BOM allowed) instead of the
`Schedule` field names.
