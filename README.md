# Campus Multi-WAN

用双网口 Linux 设备做校园网 IPv4 网关。一个物理 WAN 口连接校园网墙口，多个 MACVLAN 在各自的网络命名空间中获取 DHCP 地址，分别在锐捷 Web 门户认证。另一个以太网口给下游设备提供 DHCP 和上网。

```text
校园网墙口 ── WAN 网口 ── wan1 / wan2 / wan3 ── IPv4 网关 ── LAN 网口 ── 下游设备
```

路由器把新连接轮询分配给通过 HTTP 204 探测的 WAN，同一条连接始终走选中的出口。多连接下载和多个客户端可以利用线路总带宽。单连接速度由选中的 WAN 决定，总速率也受物理网口和上游链路限制。

## 环境和配置

- 用 Debian、Ubuntu 或 Armbian，Python 3.11 或更新版本。内核需要支持网络命名空间、MACVLAN、veth 和 nftables。
- 用单独的 USB 网口、Wi-Fi 或串口管理路由器。运行时，项目会接管专用 LAN 网口，并将它移入路由命名空间。停服务时会归还该网口。
- 保持 WAN 口处于 UP 状态。LAN 口应由项目独占，在网络管理器中将其设为不自动配地址。部署前可用 `ip -br link` 和 `ip -br addr` 确认网口。
- 上游墙口须允许这些 MAC 同时获取 DHCP。按校园网允许的账号和在线会话数逐条认证。

```sh
sudo apt install python3 iproute2 nftables procps dhcpcd-base dnsmasq-base curl
sudo install -m 0600 config.example.toml /etc/campus-multiwan.toml
sudoedit /etc/campus-multiwan.toml
sudo ./campus-multiwan check
```

在配置中填写实际 WAN、LAN 网口，选择与校园网网段相异的 LAN 和中转网段，填写 LAN 客户端可访问的 IPv4 DNS。每个 `[[wan]]` 填一个不同的本地管理 MAC。示例配置定义三路，支持一到八路。

`portal_origin` 填校园网重定向到的锐捷门户的协议、IPv4 地址和端口。内置登录适用于 `/eportal/index.jsp` 的普通锐捷账号密码登录配置，校验登录目的地和表单选项后提交一次。带验证码、运营商选项、账号前缀或密码加密的门户应使用官方登录页面。

选择未认证时会被门户拦截、已认证时返回 HTTP 204 的探测地址。若设备本身无法解析 `probe_url` 的域名，可以填写相应的 `probe_ip`，也可配置返回 204 的自建 IPv4 探针。每条线路在自己的命名空间内发起探测。

## 启动和认证

先以前台模式部署。保留独立管理通道，再执行以下命令。

```sh
sudo ./campus-multiwan run
```

在另一个终端操作。各路获取 IPv4 地址后，命令会交互读取账号和密码。

```sh
sudo ./campus-multiwan status
sudo ./campus-multiwan login wan1
sudo ./campus-multiwan login wan2
sudo ./campus-multiwan login wan3
sudo ./campus-multiwan status
```

`status` 中 `online: true` 表示该 WAN 已通过探测并参与新连接分流。探测失败后，后续新连接会分配给其余在线 WAN；原连接重连后可重新选择出口。认证只在命令执行时读取，账号密码无需写入配置。需要释放某条线路的在线会话时，先运行 `sudo ./campus-multiwan logout wan2`，把编号替换为对应的 WAN。

从 LAN 口接入一台自动获取 IPv4 的电脑。确认它获得配置中的地址、网关和 DNS，再用多连接下载测速。`status` 显示各 WAN 的命名空间，可以用 `sudo ip netns exec <WAN命名空间> nft list table ip campus_multiwan` 查看该路 NAT 计数。停止前台路由器用 Ctrl+C。

## 用 systemd 运行

结束前台试运行后，将项目和服务安装到固定位置。

```sh
sudo install -d -m 0755 /opt/campus-multiwan/campus_multiwan
sudo install -m 0755 campus-multiwan /opt/campus-multiwan/
sudo install -m 0644 campus_multiwan/*.py /opt/campus-multiwan/campus_multiwan/
sudo install -m 0644 systemd/campus-multiwan.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start campus-multiwan
sudo /opt/campus-multiwan/campus-multiwan status
```

系统重启时可用 `sudo systemctl enable campus-multiwan` 自动建立路由。各 WAN 的在线状态由门户决定，需要时重新交互认证。修改网口或线路配置后，重启服务使其生效。

回退时运行 `sudo systemctl stop campus-multiwan`。服务会结束 DHCP 进程、清理命名空间并归还 LAN 网口。如果服务被强制结束，停止后可运行 `sudo /opt/campus-multiwan/campus-multiwan cleanup` 回收这次运行的资源。
