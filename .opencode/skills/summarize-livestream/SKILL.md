---
name: summarize-livestream
description: 用 tools/summarize.py 总结或对标分析 B 站直播间。用户说“总结/复盘今天这场直播”“总结青荼/苏狸狸今天的直播”“按时间段总结中午场”“研究/对标某个主播怎么播”时使用；支持 self_review 自身复盘与 benchmark 对标学习，自动匹配 configs/*.json、logs/、records/ 和 MySQL 流水，生成 Markdown + 完整图 + 一页速览图 + 结构化 JSON。
---

# 总结直播内容（summarize.py）

项目根目录：`/Users/ZQA4SGH/Documents/bili-whisper`

## 前置条件

- `tools/.dsSecretKey` 里有 DeepSeek Key；`.env` 里配好 MySQL。
- 已安装 `requirements-tools.txt`，并执行过 `python -m playwright install chromium`。
- `configs/` 下有对应直播间的 JSON 配置。

## 先确认四件事

1. **哪一位主播 / 哪个房间**：从用户的话里找名字，然后在 `configs/` 里找对应配置。
   - 例：青荼 → `configs/青荼.json`；苏狸狸 → `configs/sulili.json`。
   - 配置里包含 `room_id` 和 `streamer_name`，以配置为准。
   - 名字对不上或同时有多位主播时，先问清楚，不要猜。
2. **哪一天**：用户说“今天”就用系统当天日期（`date +%F`）；说“昨天”用前一天；说具体日期就用该日期。
3. **整场还是某个时段**：用户说“中午场”“下午场”“PK 那一段”时，先看 `logs/` 里这场直播的起止时间，再用 `--start/--end` 限定；没有明确时段就总结整天。
4. **分析模式**：
   - 复盘自己的主播 → `self_review`（默认，不用传 `--mode`）。
   - 研究别的主播、给委托方学习方法论 → `benchmark`。
   - 用户没明说但提到“对标 / 学习别人 / 研究这个主播 / 我们能不能照着做”，用 benchmark 并先问：**委托方是谁、什么品类/粉丝规模、本次最想解决什么**。

## 先检查有没有数据（避免白花 API 费用）

```bash
ls -lt logs/<主播>_<room_id>_* 2>/dev/null | head
ls -lt records/live_record_<room_id>_* 2>/dev/null | head
```

- 没有当天的转写日志：直接告诉用户“今天没有找到转写日志”，不要调用模型。
- 最新日志文件 mtime 在 1-2 分钟内还在变化：说明直播可能还在进行，先说明“这是截至 XX:XX 的快照”，建议下播后重跑。
- 日志有、录像没有也没关系；报告会标注“未匹配到录像”，总结仍可基于日志和数据库。

## 执行总结

**self_review（自己的主播，默认）：**

```bash
python3 tools/summarize.py --config configs/<配置>.json --date YYYY-MM-DD
```

**某个时段（例如中午场 11:20-14:06）：**

```bash
python3 tools/summarize.py --config configs/<配置>.json \
  --date YYYY-MM-DD --start 11:20 --end 14:06
```

**benchmark（对标学习，读者是委托方）：**

```bash
python3 tools/summarize.py --config configs/<被研究对象>.json \
  --date YYYY-MM-DD \
  --mode benchmark \
  --client-streamer "委托主播/团队名" \
  --client-context "新主播，粉丝约 500，做情感聊天，想学习方法论" \
  --goal "学习互动节奏、收尾方式和活动规则讲解"
```

**常用选项：**

- `--no-png`：不要图片，只出 Markdown
- `--no-brief`：不生成一页速览
- `--no-validate`：关闭数字/时间/原话/因果/隐私等自动校验（默认开启）
- `--llm-review`：额外用一次独立模型做语义审核（增加成本）
- `--dry-run`：只生成 Prompt，不调用 DeepSeek（排查时段/数据时用）
- `--evidence`：即使转写不超长也先做结构化证据提取
- `--reuse-evidence`：`source_hash` 匹配时复用已有证据
- `--session-dir reports/sessions/<主播>/<场次>`：把 Markdown/PNG 和 JSON 写到同一个目录
- `--full-layout single` / `--columns 3`：调整完整图版式

运行后从 stdout 里取路径：

- `📄 Markdown: ...`
- `🖼️ 完整长图: ...`
- `🖼️ 一页速览图: ...`
- `🧾 结构化产物: ...`（metadata/metrics/evidence/validation）

默认文件名：

- self_review：`<主播>_<日期>_<时间戳>.md/.png`
- benchmark：`<主播>_<日期>_benchmark_<时间戳>.md/.png`
- 速览：`..._摘要.png`

## benchmark 的额外注意事项

- 报告读者是委托方，不要给被分析主播写“下一场整改方案”。
- 普通观众会被匿名化为“观众A / 观众B”；**不要**在给用户的回复里还原真实昵称、财富等级或账号等级。
- 报告重点是：可迁移技巧、适用条件、委托方下一场实验、不宜照搬的做法、研究限制。
- 如果用户只给了一个主播名、没说委托方背景，尽量问一句；问不到就用 `--client-streamer "委托方"` 并在总结里注明背景未知。

## 给用户的总结怎么写

不要只丢文件路径。先读 `_摘要.md`（需要细节再读完整 `.md`），再用中文组织。

**self_review：**

1. **场次与时间**：例如“13:19-15:31，约 2 小时 12 分”。
2. **关键数据**：总流水、付费人数/集中度、弹幕/活跃人数、进场/去重人数、峰值时段。
3. **做得好的 2-4 点**：带时间戳、原话或数据。
4. **主要问题 2-4 点**：只描述可观察现象，语气对事不对人。
5. **下一场 3 个可验证实验**：做什么、观察什么指标。
6. **核心观众沟通建议**（如果报告里有）：挑 2-3 位，给一句可念的话术。
7. **文件路径**：完整图、速览图、Markdown。

**benchmark：**

1. **研究对象与场次**。
2. **最值得学的 3 项技巧**：时间戳 + 适用条件 + 委托方实验。
3. **关键数据**：只讲结构与边界，不承诺增长。
4. **不宜直接复制**：依赖的人设/粉丝关系/活动规则。
5. **研究限制**：单场样本、匿名化、数据缺失。
6. **文件路径**。

## 数据口径与常见坑

- **时间**：`gift_records/danmu_messages.timestamp` 是本地时间；`entry_user_records.created_at` 是数据库时区（通常 UTC）。工具会换算，进场数字异常时先说明口径。
- **流水 ≠ 到手收入**：未扣平台分成与税；不要把它当主播收入。
- **付费人数**：只统计金额 > 0 的用户；免费礼物用户单独统计，不计入付费人数。
- **昵称变更**：按 `user_id` 去重，同一用户改昵称不会重复计数。
- **盲盒/活动礼物**：`total_price` 是实际消费，`gift_price` 是面值，二者可能不一致；报告会分列。
- **大航海名单**：是分析时快照，不是本场在线人数或本场付费人数。
- **进场人次**：不是独立观众数；报告会同时给去重人数。
- **分时**：首尾不足一小时是“部分时段”，不要和完整小时直接比。
- **弹幕采样**：长弹幕会被采样（全时段 + 付费/峰值窗口优先），报告会注明保留行数；原始频次以数据库为准。
- **弹幕入库可能晚于转写**：遇到覆盖不一致，在总结里注明弹幕从 XX:XX 开始。
- **录像可能被清理**：`records/` 会轮换，报告写“未匹配到录像”不代表内容缺失。
- **不要编造**：所有数字和原话以报告/数据库/日志为准；缺失写 unknown，不写 0。

## 如果用户还要切片

self_review 报告的「五、精彩片段」里通常有时间点、传播点和二创方向；benchmark 报告没有专门的名场面章节，可从「关键互动案例」找。

1. 用文件名里的 epoch 秒确定录像起点：`live_record_<room>_<epoch>.mp4`。
2. 用 `ffprobe` 确认真实时长，目标时间减去录像起点得到偏移秒数。
3. 用 ffmpeg 截取（保留原画质）：

```bash
ffmpeg -y -ss <开始秒> -t <时长秒> -i records/<录像>.mp4 \
  -c copy -movflags +faststart records/Clip_<主播>_<日期>_<时间>_<标签>.mp4
```

一般每个切片 2-2.5 分钟，前后各留 20-30 秒上下文。

## 提交与隐私

- `reports/`、`.dsSecretKey`、`.bili_credential.json` 不要提交。
- `configs/` 里的个人配置默认不要提交；只有用户明确要求提交某个配置时才加入 git。
- benchmark 模式不要在回复里输出普通观众真实昵称或等级信息。

## 示例

**总结青荼今天的直播：**

```bash
date +%F
python3 tools/summarize.py --config configs/青荼.json --date "$(date +%F)"
```

**总结苏狸狸今天中午这场：**

```bash
python3 tools/summarize.py --config configs/sulili.json \
  --date "$(date +%F)" --start 11:20 --end 14:06
```

**复盘昨天青荼的直播：**

```bash
python3 tools/summarize.py --config configs/青荼.json \
  --date "$(python3 -c 'from datetime import date,timedelta; print(date.today()-timedelta(days=1))')"
```

**对标学习苏狸狸，给新主播找方法：**

```bash
python3 tools/summarize.py --config configs/sulili.json \
  --date 2026-11-17 --mode benchmark \
  --client-streamer "我的主播" \
  --client-context "新主播，粉丝 500，做情感聊天" \
  --session-dir reports/sessions/苏狸狸/20261117_benchmark
```
