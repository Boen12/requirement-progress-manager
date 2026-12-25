# 需求进度管理 · Linux 部署说明（方案①：server.py 单进程直供）

架构：其他人浏览器 ──► server.py :8080（单进程：页面 + 共享数据 + AI 转发）
不需要 nginx、不需要 ai_proxy.py、不需要 Docker，全程只有 **1 个 Python 进程**，systemd 托管。

## 一、准备

```bash
# 1. 建目录
sudo mkdir -p /opt/rpm

# 2. 上传文件（在你本机执行，把两个文件传到服务器）
scp server.py 需求进度管理.html user@内网IP:/opt/rpm/

# 3. 确认 Python 版本（server.py 零依赖，无需 pip install 任何东西）
python3 --version        # 要求 3.8+
```

## 二、注册 systemd 服务（开机自启 + 崩溃自动重启）

```bash
sudo cp rpm.service /etc/systemd/system/rpm.service
sudo systemctl daemon-reload
sudo systemctl enable --now rpm
systemctl status rpm          # 看到 active (running) 即成功
```

服务单元要点：`/opt/rpm` 为工作目录，监听 8080，`Restart=always` 崩溃 3 秒后自动拉起，日志走 journalctl。

## 三、防火墙放行

```bash
# firewalld（CentOS/RHEL/openEuler）
sudo firewall-cmd --add-port=8080/tcp --permanent
sudo firewall-cmd --reload

# 或 ufw（Ubuntu/Debian）
sudo ufw allow 8080/tcp
```

云主机/虚拟化平台另有安全组的话，安全组里也要放行 8080。
想直接用 80 端口访问：把 `rpm.service` 里的 8080 改成 80，并加一行 `AmbientCapabilities=CAP_NET_BIND_SERVICE` 后 daemon-reload 重启服务。

## 四、AI 建任务（可选）

```bash
sudo tee /opt/rpm/ai_config.json << 'EOF'
{
  "endpoint": "https://api.deepseek.com/v1/chat/completions",
  "key": "sk-你的key",
  "model": "deepseek-chat"
}
EOF
sudo systemctl restart rpm
```

配置后所有人浏览器里「AI 建任务」直接用，无需各自填 Key（请求同源，无 CORS 问题）。
未配置则 AI 按钮提示"服务器未配置 AI"，不影响其他功能。

## 五、钉钉周报机器人（可选）

1. 在钉钉群里：群设置 → 智能群助手 → 添加机器人 → 自定义机器人，安全设置选「加签」或「自定义关键词」，拿到 Webhook 地址和 Secret。
2. 点击页面顶部「🤖 钉钉设置」：只填 Webhook、Secret（或关键词），勾选启用机器人；点「🧪 发送测试消息」验证连接。
3. 打开「📝 周报」：时间范围选「本周／近两周／自定义」（默认本周，选完即按该区间涉及的需求统计；可勾选含归档、含已取消）。汇报内容为 Markdown，按负责人分组，条目格式为「序号.需求号 任务名 状态」，组内按需求号排序，无需再选排序方式。
4. 同弹窗「推送设置」区：勾选「开启定时推送」，选星期和时间（如周一 09:00），点「💾 保存推送设置」；选项改动也会自动保存，该范围同时用于服务器定时推送。
5. 配置保存在服务器同目录 `dingtalk_config.json`，浏览器不存 Secret。
6. 定时任务由 server.py 内置线程执行（每 30 秒检查一次），**浏览器关掉也会推送**；同一周只发一次，重启服务不会重复发。
7. 手动推送：周报弹窗里生成内容后点「📤 推送钉钉」，发送的就是文本框内容。

### 创建需求后 @ 负责人（可选）

1. 在「👤 成员管理」里给每个成员填「钉钉号」：手机号（11 位，如 13800001111）或钉钉 userId 均可，留空则不 @。填完自动保存到服务器。
   - **注意**：从钉钉聊天/资料里复制 userId 时常会带上 `/`、`@`、`\` 等符号，页面会自动清洗成纯 userId；服务端也有一层兜底清洗。若 @ 仍不高亮，通常是该 userId 与群内账号不匹配，请改用手机号或用机器人「测试连接」验证。
2. 「＋ 新增需求」弹窗勾选「📢 保存后通知负责人」，或「✨ AI 建任务」解析后勾选「📢 创建成功后通知负责人」。
3. 创建成功后服务器通过群机器人发一条消息，每条需求含四要素：需求号、任务名、负责人、**预计耗时（研发开始~结束的工作日数）**，并在群里 @ 对应负责人（手机号进 atMobiles、userId 进 atUserIds，content 内同步带纯 @ 标记）。示例：
   ```
   新建任务
   需求号：-1
   任务名：示例服务项目上线问题排查分析
   负责人：张三
   预计耗时：2026-12-16 ~ 12-20（5 个工作日）
   ```
4. 仅在服务器地址访问时可用；未填钉钉号的负责人会在提示里列出，需求本身照常创建，通知失败也不影响创建结果。

> 周报输出示例：
> ```
> 张三：
> 1.REQ-002 照片审核 已上线
> 2.REQ-003 报表导出 待开始
>
> 李四：
> 1.REQ-001 证书预审 待提测
> ```

> 注意：Secret / Webhook 属于敏感信息，`dingtalk_config.json` 权限建议设为 `600`：`chmod 600 /opt/rpm/dingtalk_config.json`。

## 六、首次数据迁移 & 日常使用

- 用你本机浏览器访问 `http://内网IP:8080/`，页面自动把本机已有数据上传到服务器（顶部提示"本机数据已上传"）。
- 其他人浏览器打开同一地址，看到/编辑的就是同一份数据，改动自动同步。
- 服务重启/断开期间，页面自动降级为本机模式（顶部有提示），数据不丢；服务恢复后重新打开页面即回到共享模式。

## 七、数据备份

核心数据在 `/opt/rpm/rpm_data.db`，钉钉配置在 `/opt/rpm/dingtalk_config.json`，建议一起备份，crontab 每天备份：

```bash
sudo mkdir -p /opt/rpm/backup
crontab -e
# 加一行（每天 02:00 备份）
0 2 * * * cp /opt/rpm/rpm_data.db /opt/rpm/backup/rpm_data_$(date +\%Y\%m\%d).db
```

## 八、常用运维命令

| 操作 | 命令 |
|---|---|
| 查看状态 | `systemctl status rpm` |
| 看实时日志 | `journalctl -u rpm -f` |
| 重启服务 | `sudo systemctl restart rpm` |
| 停止/禁用 | `sudo systemctl disable --now rpm` |
| 更新页面 | 重新 scp `需求进度管理.html` 到 /opt/rpm/，无需重启（每次请求实时读文件） |
| 更新服务端 | 重新 scp `server.py` 后 `systemctl restart rpm`（钉钉定时/API 改动需重启） |

## 故障排查

| 现象 | 排查 |
|---|---|
| 页面打不开 | `systemctl status rpm` 是否 active；`journalctl -u rpm -n 50` 看报错 |
| 别人访问不通 | 防火墙/安全组 8080 是否放行；`ss -tlnp \| grep 8080` 确认在监听 |
| AI 提示"服务器未配置 AI" | ai_config.json 是否在同目录、JSON 是否合法、改完是否 restart |
| 钉钉测试报签名错误 | Secret 是否与钉钉后台一致；服务器时间是否准确；关键词模式下消息需含关键词 |
| 定时没推送 | 页面钉钉配置里定时是否开启；`journalctl -u rpm -f` 看 `[钉钉] 定时推送失败`；本周是否已发过 |
| SELinux 发行版端口异常 | `sudo setsebool -P httpd_can_network_connect 1`（一般端口>1024 不需要） |
