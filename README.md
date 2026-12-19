# 重症患者建档系统

将入科前资料、每日诊疗记录、医嘱、查房、检验和监测信息，整理为按患者及自然日组织的 Word 档案和 MySQL 结构化记录，并支持第五章病情总结生成、证据审核和持续增量更新。

本项目是脚本式流水线，没有独立 Web 服务或 Python 包安装入口。**所有命令均从项目根目录运行**；部分脚本按 `Path.cwd()` 定位数据与配置。

## 1. 功能与处理边界

- **每日建档**：同一患者同一自然日的源行去重归并；手术、操作、抢救和检验按实际事件时间重排，保留跨日手术起止时间。
- **数据清洗**：合并重复查房、清除空值和元数据，整理医嘱，突出危急值、重要异常和监测变化；保留源行数及 `info_id` 追溯。
- **结构化入库**：历史 Word 预检、解析和导入，保护已由每日任务生成的较新数据库内容。
- **模型摘要**：生成入科前精简内容和第五章；按日简要记录之后，独立给出完整病程趋势。
- **增量维护**：按上海时区前一自然日扫描来源，支持指定日期、历史补建、来源哈希幂等和受控并发。
- **证据审核**：候选生成、本地质检、独立审核、修订、精确稿复核、版本校验和事务发布。

缺失资料、数值/单位不明确、时间线或结局冲突需要留待核实。模型生成成功、进入队列或程序校验通过，均不等于内容已批准。第五章批准只覆盖送审版本及字段，不代表所有历史每日正文已全文审核，也不替代临床签审。

## 2. 架构与模块

```text
入科前/每日 Excel 或 MySQL patient_info
             |
             v
字段解析 -> 同日归并 -> 自然日重排 -> 清洗和来源追溯
             |
             +----> Word 档案 + CSV 索引
             |
             v
每日五类事实 -> 模型生成日档及第五章候选
             |
             v
结构/日期/关键事实检查 -> 独立审核 -> 修订 -> 精确稿复核
             |                                  |
             +---- 待审/待核，保留旧版             v
                                  版本匹配 -> 凭证和正文事务发布
                                                |
                                                v
                                  数据库回读、审计和后续增量
```

| 文件 | 职责 |
| --- | --- |
| `scripts/build_patient_archive.py` | Excel加载、归并、清洗和Word渲染；核心入口 `build_document_from_rows()` |
| `scripts/import_patient_archives_to_db.py` | 历史Word预检、解析、导入 |
| `scripts/patient_archive_db.py` | MySQL表结构、读写、内容哈希 |
| `scripts/sync_patient_archives.py` | 将新增日记录合并进已有Word，并重编日档编号 |
| `scripts/sync_patient_archives_db.py` | 数据库目标日预处理、模型生成、增量/全历史重算 |
| `scripts/bootstrap_patient_archive.py` | 新患者历史档案初始化 |
| `scripts/backfill_patient_archives_db.py` | 按来源扫描历史缺口、接续补建和报告 |
| `scripts/gpt_publication_gate.py` | 审核协议、证据引用、精确稿复核和发布保护 |
| `scripts/publish_gpt_review.py` | 待审包准备、库存检查和审核后发布 |
| `scripts/run_deepseek_reviews.py` | 当前DeepSeek审核任务、处理账本和发布回读 |
| `scripts/regenerate_deepseek_fifth_chapters.py` | 第五章独立重建、分块、事实清单及质量修复 |
| `scripts/validate_patient_archives.py` | 批量Word完整性检查 |
| `scripts/rebuild_validation_failures.py` | 根据校验报告重建失败档案 |

### 数据库对象

- `patient_info`：已有临床来源表，需由部署环境提供，项目不会凭空建立源病历。
- `icu_daily_archive`：以 `(patient_id, archive_date)` 唯一标识每日档案。
- `icu_disease_summary`：按患者保存当前第五章、摘要截止日及每日集合哈希。
- `icu_gpt_publication_review`：保存审核凭证、真实审核模型、证据与正文指纹。

表名和部分模块中的 `gpt` 是历史兼容名称。按2026-11-04最新约定，后续审核使用 **DeepSeek官方API**，当前模型为 `deepseek-flash`。旧GPT凭证保留原貌，新增凭证使用 `chapter5-independent-deepseek-v1`，不得混记。详见 [审核标准](GPT_REVIEW_STANDARD.md)。

## 3. 安装与离线验证

本机验证环境为 Python 3.13.1。建议使用 Python 3.10及以上；其他版本未逐一验证。运行依赖见 [requirements.txt](requirements.txt)，测试依赖见 [requirements-dev.txt](requirements-dev.txt)。

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest tests/ -q -p no:cacheprovider
```

Linux/macOS：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q -p no:cacheprovider
```

仅使用业务脚本可安装 `requirements.txt`。下文 `python` 指已安装依赖的解释器，可替换为相应虚拟环境路径。离线测试不需要真实Excel、数据库或模型网络；334项测试及3项子测试是最近已验证基线，不代表临床准确率。

## 4. 数据和配置

### Excel建档

在根目录提供：

| 文件 | 内容 |
| --- | --- |
| `pre_patient_info (2).xlsx` | 入科前资料 |
| `patient_info.xlsx` | 入科后每日记录 |

### 模型与数据库

根目录提供了两个不含真实密钥的样例：

```powershell
Copy-Item config.json.example config.json
Copy-Item .env.example .env.daily.local
```

修改新建文件中的占位值。已有配置不要覆盖。

| 入口 | 配置读取方式 |
| --- | --- |
| `build_disease_summaries.py`、`build_pre_summaries.py`等历史摘要脚本 | 根目录 `config.json` |
| `sync_patient_archives_db.py`、数据库连接函数 | 进程环境变量；不会自动加载 `.env` |
| `backfill_patient_archives_db.py`、`publish_gpt_review.py`、`run_deepseek_reviews.py` | `configure()`读取 `.env.daily.local`，并且仍要求 `config.json` 存在；已有环境变量优先 |
| `run_daily_db_sync.sh` | 显式加载根目录 `.env`，清除代理，要求 `.venv/bin/python` 和 `flock` |

当前审核需设置 `PATIENT_ARCHIVE_REVIEW_PROVIDER=deepseek`、官方审核地址、真实API Key和允许的审核模型；示例已按该流程填写。**生成模型配置与审核模型配置是两套独立设置。** 未配置审核不表示自动通过；程序可能进入兼容待审模式。

直接在PowerShell运行数据库同步前，可将本项目简单 `KEY=VALUE` 格式配置载入当前进程：

```powershell
Get-Content .env.daily.local | ForEach-Object {
    $configLine = $_.Trim()
    if ($configLine -and -not $configLine.StartsWith('#')) {
        $configPair = $configLine.Split('=', 2)
        [Environment]::SetEnvironmentVariable($configPair[0].Trim(), $configPair[1].Trim(), 'Process')
    }
}
```

该格式不解析Shell变量、引号或多行值，保持与项目读取器一致。需要在有权限的环境提供MySQL连接、源表、归档表读写及发布触发器权限。`.env*`、真实 `config.json` 和病例数据留在本地，源码包只包含样例。

## 5. 常用工作流

以下命令以已准备相应数据和配置为前提。`PATIENT_ID` 和 `YYYY-MM-DD` 是需替换的占位值。

### 5.1 Word初建、校验和修复

```bash
# 单患者
python scripts/build_patient_archive.py --patient-id PATIENT_ID

# 全量建档；每批使用独立子目录
python scripts/build_patient_archive.py --all --output-dir output/patient_archives --workers 8

# 校验并根据报告重建失败项
python scripts/validate_patient_archives.py output/patient_archives
python scripts/rebuild_validation_failures.py output/patient_archives --workers 8

# 将Excel新增日期同步进现有Word
python scripts/sync_patient_archives.py output/patient_archives --workers 8
```

主建档脚本支持 `--source union|post|pre|overlap`、`--limit`、`--overwrite` 和 `--workers`。批量索引为 `patient_archive_index.csv`，中断后使用相同目录重跑会跳过已有条目；需要重建才加 `--overwrite`。

基础Word主要包含患者主档、入科前资料、每日档案和来源索引；第五章由后续摘要流程补充。完整原始长字段保留在来源，Word仅展示精简追溯索引。

### 5.2 历史摘要脚本

```bash
python scripts/build_pre_summaries.py output/patient_archives --workers 4
python scripts/build_disease_summaries.py output/patient_archives --workers 4
```

这些命令需要模型网络并直接修改Word，默认跳过已处理项，覆盖需加 `--overwrite`。它们是历史生成入口，不等于当前数据库审核发布已完成。独立第五章重建及对比实验脚本的参数使用各自 `--help` 查询；旧默认源批次可能已归档，须显式指定可用来源。

### 5.3 Word入库

```bash
# 只解析、校验和计算哈希；不连接MySQL
python scripts/import_patient_archives_to_db.py output/patient_archives_template_style_20260909_final --dry-run --report output/initial_import_dry_run.json

# 实际写入，需要数据库环境变量
python scripts/import_patient_archives_to_db.py output/patient_archives_template_style_20260909_final --report output/initial_import_report.json
```

默认UPSERT保护已有每日任务生成的较新内容；`--force-overwrite-generated` 会解除这项保护，仅用于明确的恢复操作。数据库已有发布保护触发器时，第五章写入仍须匹配合法审核凭证，不能用旧导入脚本绕过审核。

### 5.4 数据库每日增量与历史补建

```bash
# 需要数据库连接；不建表、不调用模型、不写数据库
python scripts/sync_patient_archives_db.py --target-date YYYY-MM-DD --dry-run

# 生成并处理目标日，默认目标日为上海时区昨天
python scripts/sync_patient_archives_db.py --target-date YYYY-MM-DD --workers 3

# 历史缺口扫描与补建；会调用模型/写入本地候选，发布受审核门禁约束
python scripts/backfill_patient_archives_db.py --workers 8 --passes 1
```

常规增量把目标日五类正文、目标日摘要及新全程趋势联合生成，其他日期摘要由程序保留。旧摘要结构不兼容或增量响应失败时，回退到按完整日期块分批重算；单日超过上限会阻断，不截断病历。历史补录结合全部已入库日处理，不把摘要截止日退回旧日期。

新患者先初始化可用历史档案；已有患者出现来源日期缺口时需补齐或待核。同源哈希命中可跳过，`--force`可强制重算。每日正文、第五章和凭证按单患者事务发布，失败回滚；不同患者可受控并发。

### 5.5 当前审核任务

```bash
# 仅处理已有候选，最多尝试指定数量；也可能调用模型和发布
python scripts/run_deepseek_reviews.py --limit 20

# 先生成增量候选，再审核队列和回读验证
python scripts/run_deepseek_reviews.py --daily --limit 300
```

审核要求引用可定位原文、重要事实与日期完整、修订后再次复核精确稿。DeepSeek使用独立请求复核，并记录真实审核模型；未获批准、来源变动或版本不匹配均不发布。

**该审核任务目前是现有部署的接续工具，不是解压源码后即可运行的一键初始化入口。** 它仍读取 `output/incremental_full_audit_20261027/next_packets_1104_1436_followup.json` 中的来源待核状态，并依赖现有来源、队列及历史记录。源码包不含这些临床资料。迁移时需另行迁移授权运行数据，保留真实待核清单，不能创建空状态冒充已核实。

当前项目约定每日08:00执行日任务；仓库提供脚本，**解压或安装依赖不会自动创建Windows计划任务或cron**。Linux入口 `bash scripts/run_daily_db_sync.sh` 使用文件锁防止重叠；Windows审核/补建入口使用相应跨平台锁。不要同时启动重复任务。

### 5.6 库存检查

```bash
python scripts/publish_gpt_review.py --inventory
python scripts/publish_gpt_review.py --install-db-guard
```

库存命令读取数据库并刷新本地库存文件，不代表完成语义审核。安装保护命令会修改数据库审核表/触发器，按部署权限执行。手工送审和发布参数见 `python scripts/publish_gpt_review.py --help`。

Word同步与数据库增量是两条流程：数据库发布后，不应假定所有已有Word也已自动同步。

## 6. 上下文与输出限制

| 流程 | 默认输入阈值 | 默认输出/分批 |
| --- | --- | --- |
| 历史入科前/病情摘要 | 15,000字符 | 4,096 Token，可由配置或CLI覆盖 |
| 独立DeepSeek第五章重建 | 24,000字符 | 8,192 Token，片段摘要再合并 |
| 直接数据库同步 | 50,000字符 | 每日12,288、总结16,384 Token；每批最多30天 |
| 补建入口的备用默认值 | 200,000字符 | 每日/总结16,384 Token；每批8天；已有环境配置优先 |
| 审核API证据包 | 180,000字符 | 超限不静默截断，留待分批处理 |

字符阈值不是模型Token容量。目标日事实、旧日摘要、旧趋势和原始审核证据分开组织；旧模型摘要不是新事实的唯一依据。真实运行值以相应脚本和环境变量为准。

## 7. 目录、报告和运行数据

```text
项目根目录/
├── scripts/                  # 建档、同步、审核、校验和打包脚本
├── tests/                    # 离线回归测试
├── docs/
│   ├── reports/              # 正式技术报告Markdown及PDF
│   └── superpowers/          # 历史设计和实施计划
├── output/                   # 本地病例、队列、审计；不进入源码包
├── releases/                 # 源码ZIP及SHA-256校验文件
├── requirements.txt
├── requirements-dev.txt
├── config.json.example
├── .env.example
├── GPT_REVIEW_STANDARD.md
└── README.md
```

`output/README.md` 是现有本地目录的用途索引。保留现用档案、建档基线、待审包、审核凭证、关键实验及必要审计；旧批次放在项目外备份。虽然 `/output/` 已加入忽略规则，部分历史档案仍被Git跟踪，因此**不能直接用全部Git跟踪文件生成交付包**。

技术报告包含5例/20例历史实验、架构、工作流、核心代码、提示词和上下文工程：

- [Markdown补充版](docs/reports/重症病例建档与数据管理技术工作报告_补充版_20261108.md)
- [PDF补充版](docs/reports/重症病例建档与数据管理技术工作报告_补充版_20261108.pdf)

报告数据是注明日期的历史快照。代码测试通过、日期完整和模型审核通过应分别统计。

## 8. 源码打包与交付

```bash
python scripts/package_project.py
```

输出 `releases/重症患者建档系统_源码_YYYYMMDD.zip` 和同名 `.zip.sha256`，日期按上海时区；可用 `--output`指定新ZIP路径。压缩包统一使用单一顶层目录，并内置 `PACKAGE_MANIFEST.json`，记录文件字节数、SHA-256及来源提交。

打包使用明确白名单：根目录说明/依赖/配置样例、`scripts`、`tests`和`docs`。排除真实配置、Excel、Word、临床原文、`output`、Git历史、运行账本、缓存、虚拟环境、历史备份和旧压缩包。正式技术报告仅包含`docs/reports`一份，避免根目录副本重复。

包内不含源病历、数据库或审核状态，不能代替完整生产备份。包内说明、离线测试和安装材料可用于代码交接；实际数据迁移另行处理。

## 9. 常见问题

| 现象 | 检查方式 |
| --- | --- |
| 找不到Excel或配置 | 确认从根目录执行，文件名匹配，已复制并填写配置样例 |
| 无模型配置/数据库环境变量 | 区分直接同步入口与读取 `.env.daily.local` 的封装入口 |
| 待审但没有发布 | 查看 `deepseek_review/latest.json`、审核轨迹及来源待核原因，不以空失败数判定完成 |
| 历史日期缺口或总结滞后 | 查看 `daily_db_backfill/latest_summary.json`，按来源补建和复核 |
| 输入超限/响应截断 | 检查该入口字符、Token和分批配置；保留完整日期块，不裁断原文 |
| 解压后审核worker缺状态文件 | 该工具依赖现有部署的历史状态，需迁移对应授权资料 |
| 回退模型或审核模型身份不符 | 检查生成/审核两套配置和真实凭证，禁止以生成模型标签替代批准 |

更完整的事实核查、证据绑定与发布要求以 [GPT_REVIEW_STANDARD.md](GPT_REVIEW_STANDARD.md) 顶部最新约定为准。
