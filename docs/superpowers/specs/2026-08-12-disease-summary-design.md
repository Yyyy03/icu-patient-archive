# 病情发展摘要（LLM 生成）— 设计文档

## 概述

新增独立脚本 `scripts/build_disease_summaries.py`，为每个患者档案生成"病情发展摘要"并写入 .docx 第 5 节。摘要由大模型根据患者入科以来的每日记录总结当前状况与病情发展趋势。增量同步后摘要需结合新增记录更新。

## 大模型配置

- 接口：OpenAI 兼容 `https://openai.seu.edu.cn/v1`
- 模型：`qwen3-235b-thinking-2507`
- API key：存于根目录 `config.json`（加入 `.gitignore`，不进版本库）

```json
{
  "base_url": "https://openai.seu.edu.cn/v1",
  "api_key": "YOUR_API_KEY",
  "model": "qwen3-235b-thinking-2507"
}
```

## 数据流

```
读取 config.json
  ↓
读取 patient_archive_index.csv 获取患者清单
  ↓
对每个患者（有界并发 4，--workers 可调，ThreadPoolExecutor）：
  1. 打开已有 .docx，解析是否已有"5. 病情发展摘要"段
  2. 用清洗逻辑生成"每日档案纯文本"（复用 build_patient_archive 归并/清洗函数，不渲染 Word）
  3. 调大模型：旧摘要（如有）+ 每日文本 → 生成新摘要
  4. 新摘要写回 .docx 第 5 节（追加或替换）
  5. 失败重试（指数退避 2s/4s/8s，共 3 次）
  6. 断点续跑（已有第 5 节默认跳过，除非 --overwrite）
```

## 喂给大模型的数据

新增函数 `build_daily_text_summary(post_rows)`，复用现有清洗函数（`merge_post_rows_by_date`、`build_daily_order_timeline`、`build_daily_rounds_summary`、`build_daily_progress_summary`、`abnormal_lab_groups`、`monitor_findings` 等），把每日内容拼成结构化纯文本（日期 + 医嘱 + 查房 + 病程 + 检验异常 + 监测），而非渲染成 Word。大模型看到的内容与档案一致，token 量可控。

## 提示词设计

```
系统提示：你是重症医学科主任医师，请根据患者入科以来的每日记录，
总结患者当前状况和病情发展趋势。

要求：
1. 先写一段"病情发展摘要"（150-300字），概括当前状况
2. 再列 3-6 个"关键趋势要点"，每条一句话
3. 客观、基于记录，不臆测记录中没有的信息
4. 内容精简，总篇幅控制在 500 字以内

输出格式（严格 JSON）：
{
  "summary": "……",
  "trend_points": ["……", "……"]
}
```

增量更新时，把旧摘要作为上下文传入：`以下是上次生成的摘要，请在此基础上结合新增记录更新：……`

## 写入 Word 的第 5 节

```
5. 病情发展摘要
【摘要】……（一段文字，150-300字）

【发展趋势】
• ……（要点1）
• ……（要点2）
```

复用 `sync_patient_archives.py` 已有的 XML 定位/插入逻辑（找"追溯索引"段，在末尾追加第 5 节，或找到已有第 5 节则替换）。第 5 节内容总篇幅控制在 500 字以内。

## 并发与容错

- `ThreadPoolExecutor`（IO 密集，调 API 用线程而非进程），默认 4 并发
- 每患者失败重试 3 次，指数退避
- 断点续跑：已有第 5 节的患者默认跳过；`--overwrite` 强制重算
- 大模型返回非 JSON → 重试；仍失败则记入报告跳过

## CLI

```bash
python scripts/build_disease_summaries.py output/patient_archives --workers 4
python scripts/build_disease_summaries.py output/patient_archives --overwrite --patient-id ZY000000000001
```

## 文件结构

```
scripts/
├── build_patient_archive.py       # 复用其清洗函数，新增 build_daily_text_summary
├── build_disease_summaries.py     # 新增：摘要生成脚本
├── sync_patient_archives.py       # 不改动
├── ...
config.json                        # 新增，gitignore
tests/
├── test_build_disease_summaries.py # 新增
```

## 增量更新流程

摘要更新与每日档案同步是**两个独立步骤**，无需改动 `sync_patient_archives.py`：

1. 先跑 `sync_patient_archives.py` 追加新每日记录
2. 再跑 `build_disease_summaries.py`（不带 `--overwrite`）——它会解析 .docx 已有第 5 节旧摘要 + 当前全部每日内容，重新生成更新版摘要

因为摘要脚本总是扫描 .docx 当前状态，天然支持"同步后更新摘要"。

## 测试

- mock 大模型响应，测试：
  - 每日文本生成（`build_daily_text_summary`）
  - JSON 解析
  - Word 第 5 节插入/替换
  - 增量更新（旧摘要进上下文）
  - 断点续跑
  - 篇幅控制（超 500 字截断或重试）

## 约束

- 第 5 节内容精简，总篇幅 500 字以内
- API key 不进 git（config.json 已 gitignore）
