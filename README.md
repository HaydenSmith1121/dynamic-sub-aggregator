# Dynamic 3X-UI Subscription Aggregator

这个小服务用于把 3X-UI 本机用户、外部订阅链接、手动 VLESS 节点合并成一个订阅，并动态返回 Clash 客户端需要的流量与到期响应头：

```http
Subscription-Userinfo: upload=...; download=...; total=...; expire=...
```

Clash Verge Rev、Mihomo Party、FlClash 等客户端会用这个响应头显示类似“14.6GB / 1000GB”和到期日期。

## 一键安装

在 VPS 的 SSH root 终端执行：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/HaydenSmith1121/dynamic-sub-aggregator/main/deploy/install.sh)
```

如果你想指定端口：

```bash
SUB_AGG_PORT=25888 bash <(curl -fsSL https://raw.githubusercontent.com/HaydenSmith1121/dynamic-sub-aggregator/main/deploy/install.sh)
```

## 配置

安装后编辑：

```bash
nano /etc/sub-aggregator/config.json
```

配置示例：

```json
{
  "default_update_interval": 12,
  "profiles": {
    "your-secret-token": {
      "name": "my-subscription",
      "group_name": "Proxy",
      "xui": {
        "db_path": "/etc/x-ui/x-ui.db",
        "client_emails": ["user@example.com"]
      },
      "manual_userinfo": {
        "total_gb": 1000,
        "expire": "2026-12-31"
      },
      "sources": [
        {
          "url": "https://example.com/subscription",
          "include_userinfo": true
        }
      ],
      "links": [
        "vless://uuid@example.com:443?security=tls&type=ws&host=example.com&path=%2Fws#example-node"
      ]
    }
  }
}
```

改完重启：

```bash
systemctl restart sub-aggregator
```

## 订阅地址

Clash/Mihomo：

```txt
http://你的服务器IP:25888/clash/your-secret-token
```

通用 Base64 订阅：

```txt
http://你的服务器IP:25888/base64/your-secret-token
```

原始节点文本：

```txt
http://你的服务器IP:25888/raw/your-secret-token
```

## 3X-UI 动态流量

`xui.client_emails` 必须填 3X-UI 客户端里的 `email` 字段，不是登录邮箱。服务会从 `/etc/x-ui/x-ui.db` 读取：

- 已上传
- 已下载
- 总流量
- 到期时间

如果 3X-UI 表里没有总流量或到期时间，服务会尝试从 `inbounds.settings` 里的客户端 JSON 读取。

## 外部订阅

`sources[].url` 可以填其他订阅链接。服务会：

- 合并里面的 VLESS/VMess/Trojan 节点
- 如果外部订阅返回 `Subscription-Userinfo`，会合并它的流量与到期

如果外部订阅也是同一个 3X-UI 用户的订阅，为避免重复统计，可以设置：

```json
{
  "url": "https://example.com/sub",
  "include_userinfo": false
}
```

## Nginx 反代

如果你想用域名路径，比如：

```txt
https://sub.example.com/agg/clash/your-secret-token
```

把这段加到对应 Nginx `server` 里：

```nginx
location /agg/ {
    proxy_pass http://127.0.0.1:25888/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

然后：

```bash
nginx -t
systemctl reload nginx
```

## 运维命令

```bash
systemctl status sub-aggregator
journalctl -u sub-aggregator -n 100 --no-pager
systemctl restart sub-aggregator
```

## 安全提醒

订阅 token 就是访问密码。不要把真实订阅链接、节点 UUID、3X-UI 面板密码放进公开 GitHub 仓库，只放在 VPS 本地的 `/etc/sub-aggregator/config.json`。
