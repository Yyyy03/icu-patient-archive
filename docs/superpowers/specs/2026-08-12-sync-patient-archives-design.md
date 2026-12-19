# 增量同步患者档案 — 设计文档

## 概述

新增 `scripts/sync_patient_archives.py`，实现基于已有 .docx 档案的增量追加。用户拿到新的 `patient_info.xlsx` 后运行一个命令，脚本自动检测新日期行、追加到对应患者的 .docx 中，并更新索引。

## 运行方式

```bash
python scripts/sync_patient_archives.py output/patient_archives --workers 8
```

## 数据流

```
patient_archive_index.csv （读取每个患者的 date_end）
        ↓
patient_info.xlsx （读取全部数据）
        ↓
按 patient_id 分组 → 过滤 date > date_end 的行
        ↓                        ↓
    无新行 → skip           有新行 → 归并 → 追加到 .docx
                                    ↓
                              更新索引 CSV
```

## 文件名变更

- `patient_info (8).xlsx` → `patient_info.xlsx`（`build_patient_archive.py`、`validate_patient_archives.py`、`rebuild_validation_failures.py` 同步修改）
- `pre_patient_info (2).xlsx` 保持不变

## .docx 追加细节

不对 Word 全文做语义解析。仅通过标题文本定位：

1. 在文档 body 的 XML 中查找最后一个包含 **"追溯索引"** 的段落
2. 在该段落**之前**插入新增的每日档案内容（3.X 每日档案 → 医嘱时间线 → 查房记录 → 病程摘要 → 检验异常 → 监测重点）
3. 更新"4. 追溯索引"表格，追加新日期的源行信息
4. 如果患者主档字段（建档日期范围、记录数）发生变化，更新"1. 患者主档"表格
5. 重新编排每日档案小节的编号

插入操作基于 `python-docx` 底层 XML（`lxml`），在 body 的特定元素前插入新建的段落/表格。

## 文件结构

```
scripts/
├── build_patient_archive.py       # POST_FILE 常量改为 "patient_info.xlsx"
├── sync_patient_archives.py       # 新增：增量同步
├── validate_patient_archives.py   # POST_FILE 常量改为 "patient_info.xlsx"
├── rebuild_validation_failures.py # 暂不改（它 import build_patient_archive）
tests/
├── test_build_patient_archive.py  # 无需改动（测试构造自己的行数据）
```

## 边缘情况

| 场景 | 处理 |
|------|------|
| 患者在新 Excel 中无任何新增行 | 跳过，不触碰 .docx |
| 患者无已有 .docx（新患者） | 全量调用 `build_document_from_rows` 生成 |
| .docx 缺少"追溯索引"段落（旧版档案） | 在文档末尾追加，不插入 |
| 重复运行同一 Excel | 幂等，`date_end` 不变，不产生新内容 |
| .docx 文件正在被占用（Word 打开中） | 报错跳过，记录到 stderr |

## 测试

- 单元测试：构造已有 .docx（含 1-2 天记录）+ 新行 → 验证追加后日期数、内容完整性
- 集成测试：对已有批量输出目录运行同步，验证索引一致性
- 幂等测试：连续运行两次，验证第二次无变化
- 新患者测试：索引中无该患者 → 完整生成
