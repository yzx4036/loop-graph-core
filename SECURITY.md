# 安全策略

## 报告漏洞

- **不要公开**：不要开 public issue，也不要在 issue / PR / 社交平台贴 exploit 细节、PoC 或凭据。
- **主渠道（GitHub Private Vulnerability Reporting，已启用）**：
  <https://github.com/yzx4036/loop-graph-core/security/advisories/new>
  （需登录 GitHub；从仓库 Security 页的「Report a vulnerability」也能进入。）
- **入口不可用时**：在仓库开一个**不含任何细节**的 issue（只写「需要私密安全报告渠道」并
  @yzx4036），维护者会开启私密 advisory 或提供替代渠道；也可以先通过维护者的 GitHub 账号
  （[@yzx4036](https://github.com/yzx4036)）联系。细节只走私密渠道，不要贴到公开区域。
- 报告请包含：受影响版本 / commit、Python 与操作系统、复现步骤、影响评估、是否已公开。
- 我们会：确认收到 → 评估影响 → 修复并发布 → 经你同意后在 Release notes 致谢。

## 支持版本

| 版本 | 支持 |
|---|---|
| 0.4.x（当前发布线） | 接受安全修复 |
| < 0.4 | 不再单独修复，请升级 |

0.x 阶段只维护最新 minor；修复以新版本发布（见 [CHANGELOG](CHANGELOG.md)）。

## 响应期望

以下是尽力而为的目标，不是法律承诺：

- 7 天内确认收到；
- 30 天内给出评估结论或修复计划，高危问题优先；
- 修复发布前与你同步进展；细节在你同意或已公开之前不披露。
