# 脑电与手环数据采集

这套程序在 Windows 机房内同步采集脑电和手环数据。学生机通过串口读取设备，在本机保存 CSV，并把状态和数据发给同一局域网内的监控机。监控机用浏览器查看各座位的连接状态和数据。两套设备可单独运行，也可以同时运行。

脑电学生端来自高中实验使用的 11.5 版，支持在没有内置蓝牙的电脑上用 USB 蓝牙 SPP 模块连接 BrainLink Lite。脑电监控端和手环两端来自 10.27 版。答题系统需单独运行。

![脑电设备连接示意图](physio-collection./图.png)

## 目录与端口

| 程序 | 运行位置 | 本地配置 | 端口 |
| --- | --- | --- | --- |
| [脑电监控端](eeg_monitor/eeg_monitor.py) | 监控机 | `eeg_monitor/config.ini` | 学生机连接 TCP `8889`，浏览器打开 HTTP `8879` |
| [脑电学生端](eeg_client/eeg_client.py) | 学生机 | `eeg_client/eeg_config.ini` | 连接脑电监控端 TCP `8889` |
| [手环监控端](bracelet_monitor/surveillance.py) | 监控机 | `bracelet_monitor/monitor_config.ini` | 学生机连接 TCP `8888`，浏览器打开 HTTP `8000` |
| [手环学生端](bracelet_client/main_no_gui.py) | 学生机 | `bracelet_client/config.ini` | 连接手环监控端 TCP `8888` |

网页文件随对应监控端放在 `eeg_monitor/static/` 和 `bracelet_monitor/templates/`。表中端口来自本仓库示例配置。

## 1. 准备电脑和设备

1. 安装 64 位 Python 3.12。打开 PowerShell，进入仓库根目录，创建虚拟环境并安装依赖。每台运行脚本的电脑都做一次。

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. 脑电学生机准备 BrainLink Lite、实验用的 NBEE D07A（XY-MBD07A）USB 蓝牙 SPP 模块，以及设备配套的 64 位 `thinkgear64.dll`。从原实验软件或设备供应方取得 DLL，放在 `eeg_client/eeg_client.py` 旁边。
3. 插入 USB 模块，在 Windows **设备管理器 → 端口（COM 和 LPT）** 记下设备对应的 COM 号。实验所用 CH340/CH341 USB 转串口芯片使用 CH341SER 驱动。其他模块按实际芯片选择配套驱动。 [WCH 驱动下载](https://www.wch.cn/downloads/CH341SER_EXE.html)
4. 手环学生机按设备配套方式连接手环，让它能通过串口输出数据，也记下对应的 COM 号。同一学生机同时采集两种信号时，给每种设备用各自的 COM 口。
5. 把监控机和学生机接到能互访的机房局域网。在监控机运行 `ipconfig`，记录正在使用的网卡的 IPv4 地址。将各台电脑的日期和时间校准，用于事后按时间对齐生理数据和答题日志。

## 2. 建立并填写本机配置

在仓库根目录执行下列命令。每台电脑只需复制自己运行的端所对应的配置。已配好的电脑直接编辑现有配置。

```powershell
Copy-Item .\eeg_monitor\config.ini.example .\eeg_monitor\config.ini
Copy-Item .\eeg_client\eeg_config.ini.example .\eeg_client\eeg_config.ini
Copy-Item .\bracelet_monitor\monitor_config.ini.example .\bracelet_monitor\monitor_config.ini
Copy-Item .\bracelet_client\config.ini.example .\bracelet_client\config.ini
```

- 在**脑电监控端**配置中，把 `[Network]` 的 `host` 改为监控机的局域网 IPv4。`[HTTP]` 的 `host` 可保留 `127.0.0.1`，在监控机本机看网页。需要从同一局域网的其他电脑打开网页时，再把 `[HTTP]` 的 `host` 改为监控机的局域网 IPv4。
- 在**脑电学生端**配置的 `[device]` 中，填本机头环对应的 `port` 和 `bt_mac`。MAC 填头环的 12 位十六进制地址，去掉冒号和连字符。使用自动连接时保留 `enable_spp_auto = true`。同机有手环时，可把手环的 COM 号填入 `exclude_ports`，多个端口用逗号分隔。在 `[tcp]` 填监控机的 `monitor_ip` 和这台学生机的 `seat_number`。
- 在**手环监控端**配置中，把 `monitor_ip` 改成监控机的局域网 IPv4。`monitor_port` 是学生端连入的端口，`http_port` 是网页端口。
- 在**手环学生端**配置中，填监控机的 `monitor_ip`、本机手环的 `serial_port` 和 `student_seat_number`。`student_id` 用实验编号，例如 `P001`。程序会把这个编号用于 CSV 文件名。`save_path` 默认是学生端目录下的 `data`。

同一套监控系统内，每台学生机用不同的座位号。同一学生机采两种信号时，两份配置填相同的座位号，便于清点。示例里的 `127.0.0.1` 用于同机调试。分机运行时，学生端的 `monitor_ip` 填监控机的局域网 IPv4。

## 3. 先开监控，再开学生端

每段命令使用一个独立的 PowerShell 窗口，从仓库根目录开始。监控程序运行期间，保持终端窗口打开。

**监控机**

```powershell
# 窗口 1 · 脑电监控端
Set-Location .\eeg_monitor
..\.venv\Scripts\python.exe .\eeg_monitor.py
```

```powershell
# 窗口 2 · 手环监控端
Set-Location .\bracelet_monitor
..\.venv\Scripts\python.exe .\surveillance.py
```

根据示例配置，在监控机浏览器分别打开 `http://127.0.0.1:8879/` 和 `http://127.0.0.1:8000/`。脑电脚本可能自动打开浏览器。如果自动打开的地址访问不了，按 `[HTTP]` 的绑定地址和端口手动打开。网页上确认“服务器状态”已运行，然后再启动学生端。

**学生机**

```powershell
# 窗口 1 · 脑电学生端
Set-Location .\eeg_client
..\.venv\Scripts\python.exe .\eeg_client.py
```

```powershell
# 窗口 2 · 手环学生端
Set-Location .\bracelet_client
..\.venv\Scripts\python.exe .\main_no_gui.py
```

正式采集前，先戴好设备试采一轮。监控机点击对应座位，确认连接成功且数据有更新。学生机也要打开 CSV 确认有表头和数据行，脑电通常约 60 秒写出一批。确认两项都正常后再开始答题。

## 4. 脑电蓝牙连接与 SSCOM 排障

**自动连接。** 日常使用只需给头环和 USB 模块上电，填好 `eeg_config.ini`，然后运行脑电学生端。程序通过 `pyserial` 打开串口，发送 `AT+SPP=1` 和按 MAC 连接的指令，再释放 COM 口，交给 ThinkGear DLL 读取脑电数据。

**首次找 MAC 或自动连接失败。**

1. 先停掉脑电学生端，打开 SSCOM，选 USB 模块的 COM 口。设为 **8 位数据位、无校验、1 位停止位（8N1）**，勾选**发送新行／加回车换行（CRLF）**。实验模块通常先试 `115200`。若用该速率发送 `AT` 无回显，可用 `38400` 排查模块当前的 AT 速率。采集程序继续使用示例的 `115200`。当前 ThinkGear 连接代码没有 `38400` 的波特率映射。
2. 开启脑电头环。每发一条指令先等回显。`AT` 回 `OK` 说明串口通信正常。可用 `AT+VER?` 核对模块固件。
3. 发 `AT+SPP=1` 并等 `OK`。发 `AT+SCAN=1` 启动扫描，等几秒后用 `AT+SCAN?` 查看结果。找到 `BrainLink_Lite`，记下目标头环的 MAC。有多台同名设备时，逐台开机核对并贴设备编号。
4. 发 `AT+SCAN=<头环MAC>`，用实测地址替换尖括号和其中的文字。实验模块连接后蓝灯常亮，SSCOM 可能连续显示不可读字符，这是二进制数据流。持续无数据或采不到有效值时，再检查佩戴、连接和波特率。
5. 关闭 SSCOM 的串口。回到自动模式时，把记下的 MAC 填入 `bt_mac`，保留 `enable_spp_auto = true`。如果要沿用刚建立的连接，把 `enable_spp_auto` 改为 `false` 并填对 `port`，然后启动采集程序。

## 5. 停止、检查和归档数据

先在学生端终端按 `Ctrl+C`，等程序退出并确认 CSV 已写好，再停止监控端。

| 数据 | 默认位置 | 如何核对 |
| --- | --- | --- |
| 脑电 CSV | `eeg_client/data/YYYY_MM_DD/` | 文件名带座位号和时间段。查看时间、注意力、放松度、各频段值、原始数据字段和时间戳。正常停止时还会写出剩余数据，文件名带 `final`。 |
| 手环 CSV | `bracelet_client/data/` | 文件名带实验编号和启动时间。查看时间、GSR、加速度、陀螺仪、心率和血氧字段。 |
| 运行日志 | `eeg_client/data/logs/`、`eeg_monitor/logs/`、`bracelet_client/log.txt` | 用于回查断连、串口错误和保存情况。 |

收数据时按实验日期与座位保留一份匿名编号映射。用对齐后的时间戳匹配生理数据与答题时间，并记录断连或缺测时段。

## 常见问题

| 现象 | 排查 |
| --- | --- |
| Windows 没有显示 COM 口 | 检查 USB 接口、线材和驱动。拔插一次，对照设备管理器中新增的端口。 |
| SSCOM 发 `AT` 没有回显 | 检查 COM 口、波特率和 CRLF。确认采集程序已释放串口。 |
| 扫描不到或连错脑电 | 确认已启用 SPP、头环已开机，且未被手机或另一台电脑连接。有本机蓝牙干扰时，可临时关闭本机蓝牙。逐台核对头环 MAC，尤其是同名设备。 |
| 提示 COM 口被占用 | 关掉 SSCOM 或其他使用该 COM 口的软件。脑电和手环各用一个 COM 口。 |
| 脑电 DLL 加载失败 | 确认已把 `thinkgear64.dll` 放到 `eeg_client/`，用 64 位 Python 并从该目录运行，或在 `dll_path` 写实际绝对路径。 |
| 网页能打开，座位显示离线 | 检查 TCP 服务是否在运行、监控机地址和 TCP 端口是否匹配，然后检查学生机和监控机之间的网络及 Windows 防火墙。比如在学生机运行 `Test-NetConnection <监控机IPv4> -Port 8889`，用实际地址替换尖括号和内容。手环改查 `8888`。 |
| 有连接，CSV 没有有效数据 | 检查佩戴、电量、COM 口和数据流。等待一个保存周期或正常停止再检查。手环程序可能先创建只有表头的 CSV。 |

## GitHub 发布范围

仓库包含四端代码、监控网页和 `.ini.example` 示例。`.gitignore` 会忽略实际配置、CSV、日志、虚拟环境和二进制程序。原实验的 Word 文档、设备台账和学生数据请留在实验目录。监控页面仅在可信实验局域网内使用。

脑电监控页面随附 Socket.IO 客户端，版本为 4.7.5。许可文本见 [Socket.IO 客户端许可](eeg_monitor/static/socket.io.LICENSE.txt)。
