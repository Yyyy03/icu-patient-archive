# AGENTS.md

## 常用命令

```bash
# 运行所有测试（离线，无需网络/Excel 数据，65 个测试约 2 秒）
python -m pytest tests/ -q

# 运行单个测试类（示例）
python -m pytest tests/test_build_patient_archive.py::SameDayMergeTests -v

# 为单个患者生成档案
python scripts/build_patient_archive.py --patient-id ZY000000000001

# 批量生成所有患者档案（并行）
python scripts/build_patient_archive.py --all --output-dir output/patient_archives --workers 8

# 校验已完成的批量输出（报告默认写到 <output_dir>/batch_validation_report.json）
python scripts/validate_patient_archives.py output/patient_archives

# 根据校验报告重建失败的患者档案
python scripts/rebuild_validation_failures.py output/patient_archives --workers 8

# 增量同步：从最新 patient_info.xlsx 把新增天数合并进已有 .docx
python scripts/sync_patient_archives.py output/patient_archives --workers 8

# LLM 摘要脚本（需要 config.json 和网络，修改已生成的 .docx）
python scripts/build_disease_summaries.py output/patient_archives --workers 4   # 第 5 节：病情发展摘要
python scripts/build_pre_summaries.py output/patient_archives --workers 16      # 第 2 节：入科前内容精简
```

## 架构

- **单脚本核心**：`scripts/build_patient_archive.py`（约 2800 行）是完整流水线——数据加载、归并逻辑、Word 渲染、CLI 入口都在一个文件中。没有包结构，没有 `setup.py`。
- **导入方式**：测试通过 `importlib.util.spec_from_file_location` 导入构建脚本（并 `sys.path.insert` scripts 目录），而非作为包导入。LLM 脚本和 sync 脚本则直接 `import build_patient_archive`（依赖运行时脚本目录在 `sys.path` 上）。
- **路径依赖**：模块级常量（`WORKSPACE`、`PRE_FILE`、`POST_FILE`、`OUTPUT_DIR`）及 LLM 脚本的 `CONFIG_PATH` 均按 `Path.cwd()` 解析——所有命令必须从仓库根目录运行。
- **数据依赖**：两个硬编码的 Excel 文件必须放在工作区根目录：`pre_patient_info (2).xlsx`（入科前信息）和 `patient_info.xlsx`（入科后每日记录）。`*.xlsx` 已在 `.gitignore` 中。
- **关键入口**：`build_document()` 用于单个患者；`build_all()` 通过 `ProcessPoolExecutor` 批量处理；`build_document_from_rows()` 支持传入已加载的行数据进行程序化调用（测试与下游脚本都基于它）。
- **下游脚本分工**：`validate_patient_archives.py` 读 `patient_archive_index.csv` 逐项检查 .docx（重复日期、二进制 payload、日数不匹配等）；`rebuild_validation_failures.py` 读 `batch_validation_report.json` 仅重建失败项；`sync_patient_archives.py` 把新数据增量合并进已有文档并重编日档案编号；两个 LLM 脚本直接改写 .docx 的对应章节。
- **LLM 管线**：`build_disease_summaries.py` / `build_pre_summaries.py` 用 `openai` SDK 调用 OpenAI 兼容接口，配置来自根目录 `config.json`（含 `base_url`、`api_key`、`model`，缺失即退出）。默认 `max_tokens=4096`、`max_input_chars=15000`，可用 `config.json` 字段或 `--max-tokens` / `--max-input-chars` 覆盖。上下文超限是不可重试错误，直接提示调小参数。两脚本均跳过已处理条目（除非 `--overwrite`），可用 `--patient-id` 只处理单个患者。

## 依赖

```
openpyxl python-docx openai
```

没有 `requirements.txt`、`pyproject.toml` 或 `setup.cfg`。没有 lint、类型检查或 CI 配置。

## 约定

- 所有脚本均从仓库根目录运行（`Path.cwd()` 即工作区根目录）。
- `config.json` 含 API key，已被 `.gitignore` 排除，切勿提交。
- 批量输出目录统一放在 `output/` 下。每批次使用独立子目录，内含 `patient_archive_index.csv` 和每个患者的 `.docx` 文件。
- 批量运行时索引 CSV 逐步写入；中断后使用相同输出目录重新运行即可跳过已有条目（除非加 `--overwrite`）。
## GitLab 提交规范

- 推送到 GitLab 的提交标题和正文统一使用中文。代码标识符、文件名和产品名称保留原文。
