# 上游来源与改造说明

## 来源与署名

- 上游项目：[`Andrew-liu/wechat-summary`](https://github.com/Andrew-liu/wechat-summary)
- 核对版本：v2.0.0，源提交 `1f81a80`（`Initial release of wechat-summary v2.0.0`）
- 上游作者及版权人：**Andrew-liu**
- 许可证：MIT；原 [`LICENSE`](LICENSE) 保留，未删除或替换版权声明。
- 本仓库是保留完整 Git 历史的改造副本，不是上游官方发布，也未向上游自动提交 PR。

用户先前提供的作者名 `xueyu1125` 未在源仓库中得到证实；本说明只记录可核对的实际上游。

## 本分支的第一阶段改造

1. 保留原 `decrypted_dir → parsing → prepare → validate → render` 微信报告流程。
2. 复用并扩展已有 `Source`、`Chat`、`Member`、`Message` 抽象，加入 `qq_jsonl` 和 `qq_nt` 两个只读数据源。
3. 新增 `wechat_summary.intelligence`：群、发言人、证据、人物档案、群事件、紧急度、NOW/LATER 分流和私聊简报。
4. 新增 `brief` 命令；原 `prepare` 也可以直接读取两个 QQ 数据源。
5. 加入合成 QQ JSONL、临时 NTQQ SQLite 与 Protobuf fixture，以及分流、证据归属、CLI 和拒绝加密库测试。
6. 修正 CI 中与实际 v2.0.0 目录不符的旧命令，改为运行当前包的真实测试与 QQ JSONL 简报冒烟流程。

## QQ 技术资料边界

NTQQ 字段和加密格式不是腾讯公开稳定 API。本次静态研究核对了：

- [`Kirisame-Marisa1/qq-group-digest`](https://github.com/Kirisame-Marisa1/qq-group-digest)，研究提交 `9ca39c25cbe8b8532d07967c5fbe9cd29ecff2a8`：其 `schema/ntqq-9.9.36-53644.json`、`docs/ARCHITECTURE.md` 和解析器公开了数字列、40800 Protobuf、SQLCipher 页面及版本漂移风险。
- 该项目致谢的 [`NapNeko/qq_dump_db`](https://github.com/NapNeko/qq_dump_db) 与 [`QQBackup/nt_msg_db_util`](https://github.com/QQBackup/nt_msg_db_util) 被用作进一步真实验证的线索；本次没有把它们的代码复制进本仓库，也没有运行任何取钥或解密流程。

本仓库的 QQ 适配器是依据上述公开字段语义做的有限独立实现。详细支持范围和验证要求见 [`docs/qq-support.md`](docs/qq-support.md)。上游微信功能仍归 Andrew-liu；新增改造不冒称腾讯官方能力。

## 本分支的第二阶段改造（离线官方事件层）

1. 新增 `sources/qq_official_events.py`：只读已导出的 `GROUP_MESSAGE_CREATE` / `GROUP_AT_MESSAGE_CREATE` 事件，映射到统一 `Chat/Member/Message`，并输出去重键、采集游标、缺口记录、来源健康状态和字段缺失降级审计。
2. `open_source` 与 CLI 增加 `--source-qq-official-events` / `source.type=qq_official_events`；新增虚构事件 fixture 与 5 个合成测试（同名不同人、跨群同消息 ID、重叠补采、缺口/健康、字段缺失）。
3. 核实“接一个 QQ 账号”两条路径：Mingle 可接多个不同 bot，但每个群仍需群主开启“接收全量消息”，Mingle 0.4.13 无 `groupMessages` 声明；个人号/非官方协议不实施。证据来自 2026-11-27 核对的 QQ 官方 FAQ、事件文档和本机 Mingle 代码，未做真人实测。
4. 未改动上游许可证与署名，未开 PR，未读取真实聊天库、未取钥、未联网监听。
