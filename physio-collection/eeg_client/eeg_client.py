import time
import threading
import queue
import datetime
import os
import sys
if getattr(sys, 'frozen', False):
    # 打包后：exe 所在目录（可写）
    base_dir = os.path.dirname(sys.executable)
    # 打包资源目录（只读，PyInstaller 6.x onedir 下是 _internal）
    resource_dir = sys._MEIPASS
else:
    # 源码运行：脚本所在目录
    base_dir = os.path.dirname(os.path.abspath(__file__))
    resource_dir = base_dir
import signal
import json
import re
import configparser
import ctypes
from ctypes import c_int, c_float, c_char_p
import csv
import socket
import logging
from logging.handlers import RotatingFileHandler

# [新增] 蓝牙 SPP 自动连接使用的 pyserial；未安装时程序仍可启动，但自动连接不可用
try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None


# 配置项模式: key -> (section, type)
# type: 'str', 'int', 'bool'
CONFIG_SCHEMA = {
    "dll_path": ("device", "str"),
    "port": ("device", "str"),
    "baud_rate": ("device", "int"),
    # [新增] 蓝牙 SPP 自动连接相关配置
    "bt_mac": ("device", "str"),
    "enable_spp_auto": ("device", "bool"),
    "spp_boot_delay": ("device", "int"),
    "spp_scan_timeout": ("device", "int"),
    "spp_max_retries": ("device", "int"),
    "spp_retry_interval": ("device", "int"),
    "exclude_ports": ("device", "str"),
    # [新增] AT 指令细节，便于机房调试时按模块实际行为调整
    "spp_scan_first": ("device", "bool"),          # 连接前先发送 AT+SCAN? 扫描
    "spp_scan_wait": ("device", "int"),             # 扫描后等待结果的时间(秒)
    "at_connect_command": ("device", "str"),        # 连接指令模板，{mac} 会被替换
    # [新增] AT+SPP 模式开关指令与等待
    "at_spp_command": ("device", "str"),            # 开启 SPP 模式的指令，默认 AT+SPP=1
    "spp_ok_timeout": ("device", "int"),            # 等待 AT+SPP 回 OK 的超时(秒)
    "detect_binary_data": ("device", "bool"),       # 是否把脑电二进制数据流(0xAA 0xAA)当作连接成功
    "sample_interval_ms": ("collection", "int"),
    "write_interval_seconds": ("collection", "int"),
    "data_save_path": ("collection", "str"),
    "enable_auto_read": ("auto", "bool"),
    "enable_connection_check": ("auto", "bool"),
    "connection_check_threshold_seconds": ("auto", "int"),
    "enable_tcp_send": ("tcp", "bool"),
    "monitor_ip": ("tcp", "str"),
    "monitor_port": ("tcp", "int"),
    "seat_number": ("tcp", "int"),
    "device_type": ("tcp", "str"),
    "reconnect_interval": ("tcp", "int"),
    "send_interval": ("tcp", "int"),
    "max_reconnect_attempts": ("tcp", "int"),
    "max_reconnect_interval": ("tcp", "int"),
}

# 仅这些配置项会从外置 eeg_config.ini 读取或写入
# 其余参数固定在 DEFAULT_CONFIG 中，外置文件不再暴露
EXTERNAL_CONFIG_KEYS = {
    "dll_path", "port", "baud_rate",
    # [新增] 蓝牙自动连接参数，允许在 eeg_config.ini 中按机器修改
    "bt_mac", "enable_spp_auto", "spp_boot_delay", "spp_scan_timeout",
    "spp_max_retries", "spp_retry_interval", "exclude_ports",
    "spp_scan_first", "spp_scan_wait", "at_connect_command",
    "at_spp_command", "spp_ok_timeout", "detect_binary_data",
    "monitor_ip", "monitor_port", "seat_number",
}


def _get_ini_value(parser, key, fallback):
    """从 ConfigParser 中按 CONFIG_SCHEMA 读取并转换类型"""
    section, typ = CONFIG_SCHEMA[key]
    if not parser.has_section(section) or not parser.has_option(section, key):
        return fallback
    if typ == 'int':
        return parser.getint(section, key)
    elif typ == 'bool':
        return parser.getboolean(section, key)
    else:
        return parser.get(section, key)


# ==================== 配置文件管理 ====================
class ConfigManager:
    DEFAULT_CONFIG = {
        "dll_path": "thinkgear64.dll",
        "port": "COM3",
        # [新增] 蓝牙 SPP 自动连接默认参数
        "bt_mac": "",       # 脑电模块蓝牙MAC（若用 AT+SCAN=1 可不填）
        "enable_spp_auto": True,         # 是否自动发送 AT 指令
        "spp_boot_delay": 2,             # 打开串口后等待模块上电的时间(秒)
        "spp_scan_timeout": 10,          # 等待 +SPP CONN/脑电数据 的超时时间(秒)
        "spp_max_retries": 3,            # 连接失败重试次数
        "spp_retry_interval": 2,         # 每次重试间隔(秒)
        "exclude_ports": "",             # 需要排除的端口(手环)，留空=所有端口依次尝试
        # [新增] AT 指令细节（按你在 SSCOM 上验证成功的流程）
        "spp_scan_first": False,         # 是否先发 AT+SCAN? 扫描（你的流程不需要）
        "spp_scan_wait": 3,              # 扫描后等待结果的时间(秒)
        "at_connect_command": "AT+SCAN={mac}",  # 按 MAC 连接，避免多台脑电串连
        "at_spp_command": "AT+SPP=1",    # 先开启 SPP 模式，回 OK 才继续
        "spp_ok_timeout": 2,             # 等待 AT+SPP 回 OK 的超时(秒)，超时即该端口不是脑电
        "detect_binary_data": True,      # 把脑电二进制数据(0xAA 0xAA)也当作连接成功标志
        "sample_interval_ms": 100,
        "write_interval_seconds": 60,
        "data_save_path": os.path.join(base_dir, "data"),
        "baud_rate": 115200,
        "enable_auto_read": True,
        "enable_connection_check": True,
        "connection_check_threshold_seconds": 30,
        # TCP连接配置
        "enable_tcp_send": True,
        "monitor_ip": "127.0.0.1",
        "monitor_port": 8889,
        "seat_number": 1,  # 座位号
        "device_type": "eeg",
        "reconnect_interval": 5,
        "send_interval": 5,  # 数据发送间隔(秒)
        "max_reconnect_attempts": 30,  # 最大重连尝试次数
        "max_reconnect_interval": 30,  # 最大重连间隔(秒)
    }

    @staticmethod
    def load_config(config_path: str = None) -> dict:
        """加载配置文件"""
        if config_path is None or config_path == 'eeg_config.ini':
        # 优先 exe 同目录（可写、可持久化）
            config_path = os.path.join(base_dir, "eeg_config.ini")
            # 第一次运行时 exe 同目录还没有，就从打包资源里找
            if not os.path.exists(config_path):
                bundled = os.path.join(resource_dir, "eeg_config.ini")
                if os.path.exists(bundled):
                    config_path = bundled

        if os.path.exists(config_path):
            try:
                parser = configparser.ConfigParser()
                parser.read(config_path, encoding='utf-8')
                config = {}
                for key in EXTERNAL_CONFIG_KEYS:
                    config[key] = _get_ini_value(parser, key, ConfigManager.DEFAULT_CONFIG.get(key))
                print(f"[INFO] 已加载配置文件: {config_path}")
                return {**ConfigManager.DEFAULT_CONFIG, **config}
            except Exception as e:
                print(f"[WARNING] 配置文件读取失败 ({e})，使用默认配置")
        else:
            print(f"[INFO] 配置文件不存在，创建默认配置文件")
            # 注意：这里要写回 exe 同目录，不能写回只读的 resource_dir
            save_path = os.path.join(base_dir, "eeg_config.ini")
            ConfigManager.save_config(ConfigManager.DEFAULT_CONFIG, save_path)
            return ConfigManager.DEFAULT_CONFIG.copy()

        return ConfigManager.DEFAULT_CONFIG.copy()

    @staticmethod
    def save_config(config: dict, config_path: str = "eeg_config.ini"):
        """保存配置文件"""
        try:
            os.makedirs(os.path.dirname(config_path) if os.path.dirname(config_path) else '.', exist_ok=True)
            parser = configparser.ConfigParser()
            # 只写入外置配置项，其余参数固定在代码默认值中
            sections = {}
            for key in EXTERNAL_CONFIG_KEYS:
                section, _ = CONFIG_SCHEMA[key]
                if section not in sections:
                    sections[section] = {}
                sections[section][key] = config.get(key, ConfigManager.DEFAULT_CONFIG.get(key, ""))
            for section, items in sections.items():
                parser[section] = items
            with open(config_path, 'w', encoding='utf-8') as f:
                parser.write(f)
            print(f"[INFO] 配置文件已保存: {config_path}")
        except Exception as e:
            print(f"[ERROR] 保存配置文件失败: {e}")


# ==================== 蓝牙 SPP 自动连接 ====================
# [修改] 整类重写：逐个尝试所有非排除端口、先扫描再连接、打印模块原始回显(含十六进制)
class SPPAutoConnector:
    """通过 XY-MBD07A(NBEE D07A) 的 AT 指令自动连接指定 MAC 的脑电蓝牙模块

    流程：枚举所有非排除端口 -> 对每个端口：打开串口 -> 等上电 -> (可选)AT+SCAN? 扫描
          -> AT+SCAN=<MAC> 连接 -> 读取回显直到 +SPP CONN -> 关闭串口交给 DLL
    """

    # 连接成功标记（兼容不同固件的写法）
    MARKERS = ("+SPP CONN", "+SPP_CONN", "+SPP CONNECTED")
    # 错误标记
    ERR_MARKERS = ("+ERR", "ERROR", "+FAIL")
    # 脑电二进制数据流同步字节（ThinkGear 包头）
    EEG_SYNC = b"\xAA\xAA"

    def __init__(self, config: dict):
        self.enabled = config.get("enable_spp_auto", True)
        self.mac = str(config.get("bt_mac", "")).strip().replace(":", "").upper()
        self.baudrate = int(config.get("baud_rate", 115200))
        self.boot_delay = float(config.get("spp_boot_delay", 2))
        self.scan_timeout = float(config.get("spp_scan_timeout", 10))
        self.max_retries = int(config.get("spp_max_retries", 3))
        self.retry_interval = float(config.get("spp_retry_interval", 2))
        self.configured_port = str(config.get("port", "")).strip()
        self.exclude_ports = {
            item.strip().upper()
            for item in str(config.get("exclude_ports", "")).split(",")
            if item.strip()
        }
        # AT 指令细节
        self.scan_first = bool(config.get("spp_scan_first", False))
        self.scan_wait = float(config.get("spp_scan_wait", 3))
        self.at_command_tpl = str(config.get("at_connect_command", "AT+SCAN=1"))
        # [新增] AT+SPP 开模式 + 二进制数据检测
        self.at_spp_command = str(config.get("at_spp_command", "AT+SPP=1"))
        self.spp_ok_timeout = float(config.get("spp_ok_timeout", 2))
        self.detect_binary = bool(config.get("detect_binary_data", True))

        print(f"[SPP] 自动连接配置: MAC={self.mac or '<未配置>'}, 波特率={self.baudrate}, "
              f"上电={self.boot_delay}s, 连接超时={self.scan_timeout}s, "
              f"重试={self.max_retries}次, SPP指令={self.at_spp_command}, "
              f"连接指令={self.at_command_tpl}, 排除端口={sorted(self.exclude_ports) or '无(全部尝试)'}")

    def _list_ports(self):
        """枚举当前串口"""
        if list_ports is None:
            return []
        try:
            return list(list_ports.comports())
        except Exception as e:
            print(f"[SPP][WARN] 枚举串口失败: {e}")
            return []

    def _print_ports(self, ports):
        """打印串口列表，方便机房调试时确认没有选错手环端口"""
        if not ports:
            print("[SPP] 当前未检测到任何串口")
            return
        print("[SPP] 当前串口列表:")
        for p in ports:
            excluded = p.device.upper() in self.exclude_ports
            note = "  <-- 已排除(手环等)" if excluded else ""
            print(f"[SPP]   {p.device}: {p.description}{note}")

    def resolve_ports(self):
        """返回需要依次尝试的端口列表（配置端口优先，然后是所有非排除端口）

        不再只猜一个：机房里脑电和手环都是 CH340，COM 号不固定，
        必须把所有非排除端口都试一遍，哪个能收到 +SPP CONN 就是脑电模块。
        """
        ports = self._list_ports()
        self._print_ports(ports)
        if not ports:
            return []

        candidates = [p.device for p in ports if p.device.upper() not in self.exclude_ports]
        if not candidates:
            print("[SPP][ERROR] 排除手环端口后，没有可用串口")
            return []

        # 把配置端口放到最前面（如果它在候选里）
        configured = self.configured_port.strip().upper()
        ordered = []
        if configured and configured in [c.upper() for c in candidates]:
            for c in candidates:
                if c.upper() == configured:
                    ordered.append(c)
                    break
        for c in candidates:
            if c not in ordered:
                ordered.append(c)
        print(f"[SPP] 将依次尝试端口: {ordered}")
        return ordered

    def _open_serial(self, port: str):
        """按 115200/8N1 打开串口"""
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = self.baudrate
        ser.bytesize = serial.EIGHTBITS
        ser.parity = serial.PARITY_NONE
        ser.stopbits = serial.STOPBITS_ONE
        ser.timeout = 0.3          # 读取超时短一些，便于及时打印和判断
        ser.write_timeout = 1.0
        ser.rtscts = False
        ser.dsrdtr = False
        ser.open()
        return ser

    @staticmethod
    def _print_raw(label: str, data: bytes):
        """打印模块回显：文本 + 十六进制，方便看到 ERR 码或非文本字节"""
        if not data:
            return
        text = data.decode("utf-8", errors="replace").strip()
        hex_part = " ".join(f"{b:02X}" for b in data)
        if text:
            print(f"[SPP] {label}文本: {text}  | HEX: {hex_part}")
        else:
            print(f"[SPP] {label}(非文本) HEX: {hex_part}")

    def _drain(self, ser, duration: float) -> str:
        """在 duration 秒内持续读取串口，返回累计文本，并打印每段原始数据"""
        deadline = time.time() + duration
        buffer = ""
        while time.time() < deadline:
            try:
                chunk = ser.read(256)
            except serial.SerialException as e:
                print(f"[SPP][ERROR] 串口读取异常: {e}")
                break
            if not chunk:
                continue
            self._print_raw("模块回显:", chunk)
            buffer += chunk.decode("utf-8", errors="ignore")
        return buffer

    def _try_once(self, port: str) -> bool:
        """单次尝试一个端口：上电 -> AT+SPP=1 开模式(回OK才继续) -> (扫描) -> 连接 -> 等 +SPP CONN 或脑电数据"""
        ser = None
        try:
            print(f"[SPP] 打开串口 {port} ({self.baudrate}, 8N1)...")
            ser = self._open_serial(port)

            print(f"[SPP] 串口已打开，等待模块上电初始化 {self.boot_delay}s...")
            time.sleep(self.boot_delay)

            # 清掉上电日志
            try:
                ser.reset_input_buffer()
            except Exception:
                pass

            # [新增] 第一步：AT+SPP=1 开启 SPP 模式，必须回 OK 才是脑电模块
            # 手环端口不会回 OK，从而快速跳过，不浪费 10 秒
            spp_cmd = self.at_spp_command + "\r\n"
            ser.write(spp_cmd.encode("utf-8"))
            ser.flush()
            print(f"[SPP] 已发送 SPP 模式指令: {spp_cmd.strip()}，等待 OK ({self.spp_ok_timeout}s)...")
            spp_ok = False
            spp_buffer = ""
            spp_deadline = time.time() + self.spp_ok_timeout
            while time.time() < spp_deadline:
                try:
                    chunk = ser.read(256)
                except serial.SerialException:
                    break
                if not chunk:
                    continue
                self._print_raw("SPP回显:", chunk)
                spp_buffer += chunk.decode("utf-8", errors="ignore")
                if "OK" in spp_buffer.upper():
                    spp_ok = True
                    break
            if not spp_ok:
                print(f"[SPP][WARN] 端口 {port} 在 {self.spp_ok_timeout}s 内未回 OK，判定为非脑电模块，跳过")
                return False
            print(f"[SPP] SPP 模式已开启(OK)")
            try:
                ser.reset_input_buffer()
            except Exception:
                pass

            # 可选：先扫描（默认关闭，你的流程不需要）
            if self.scan_first:
                scan_cmd = "AT+SCAN?\r\n"
                ser.write(scan_cmd.encode("utf-8"))
                ser.flush()
                print(f"[SPP] 已发送扫描指令: {scan_cmd.strip()}，等待 {self.scan_wait}s...")
                self._drain(ser, self.scan_wait)
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass

            # 发送连接指令（默认 AT+SCAN=1，连第1个设备；模板里 {mac} 可选）
            try:
                command = self.at_command_tpl.format(mac=self.mac) + "\r\n"
            except KeyError:
                command = self.at_command_tpl + "\r\n"
            ser.write(command.encode("utf-8"))
            ser.flush()
            print(f"[SPP] 已发送连接指令: {command.strip()}，等待连接...")

            # 持续读取，直到成功标记或超时
            buffer = ""
            raw_buffer = b""
            deadline = time.time() + self.scan_timeout
            while time.time() < deadline:
                try:
                    chunk = ser.read(256)
                except serial.SerialException as e:
                    print(f"[SPP][ERROR] 串口读取异常: {e}")
                    break
                if not chunk:
                    continue
                self._print_raw("模块回显:", chunk)
                buffer += chunk.decode("utf-8", errors="ignore")
                raw_buffer += chunk

                # 文本标志：+SPP CONN
                if any(marker in buffer.upper() for marker in self.MARKERS):
                    print("[SPP][SUCCESS] 检测到 +SPP CONN，蓝牙连接成功")
                    return True

                # [新增] 二进制标志：脑电数据开始流出（ThinkGear 包头 0xAA 0xAA）
                if self.detect_binary and self.EEG_SYNC in raw_buffer:
                    print("[SPP][SUCCESS] 检测到脑电二进制数据流(0xAA 0xAA)，连接成功")
                    return True

                # 看到错误码时提示，但不立即退出
                if any(em in buffer.upper() for em in self.ERR_MARKERS):
                    print(f"[SPP][WARN] 模块返回错误(+ERR)，可能是设备未开机/未配对")

            print(f"[SPP][ERROR] 等待连接超时（{self.scan_timeout}s），本端口 {port} 连接失败")
            return False

        except serial.SerialException as e:
            print(f"[SPP][ERROR] 串口 {port} 打开/读写失败: {e}")
            return False
        except Exception as e:
            print(f"[SPP][ERROR] 自动连接异常: {e}")
            return False
        finally:
            if ser is not None:
                try:
                    ser.close()
                    print(f"[SPP] 已释放串口 {port}")
                except Exception:
                    pass

    def auto_connect(self, max_attempts: int = None):
        """自动连接：每个重试轮次里逐个尝试所有候选端口，成功返回 (True, 端口)"""
        if not self.enabled:
            print("[SPP] 自动连接已关闭（enable_spp_auto=False），直接使用配置端口")
            return True, self.configured_port

        if serial is None:
            print("[SPP][ERROR] 未安装 pyserial，无法发送 AT 指令，请先执行: pip install pyserial")
            return False, self.configured_port

        # MAC 必填：用 AT+SCAN={mac} 时必须填 bt_mac，避免多台脑电串连
        if not self.mac:
            print("[SPP][ERROR] 未配置 bt_mac！请在 eeg_config.ini 填写本台脑电的 MAC，避免连到别人的设备")
            return False, self.configured_port

        attempts = self.max_retries if max_attempts is None else max_attempts

        for attempt in range(1, attempts + 1):
            print("=" * 60)
            print(f"[SPP] 第 {attempt}/{attempts} 轮连接尝试 (MAC={self.mac})")

            ports = self.resolve_ports()
            if not ports:
                print(f"[SPP][ERROR] 未找到可用串口，{self.retry_interval}s 后重试")
            else:
                for port in ports:
                    print("-" * 40)
                    if self._try_once(port):
                        # 给模块一点时间稳定，并确保串口彻底释放后再交给 DLL
                        time.sleep(0.5)
                        return True, port
                    print(f"[SPP] 端口 {port} 连接失败，换下一个端口")

            if attempt < attempts:
                print(f"[SPP] 本轮所有端口均失败，{self.retry_interval}s 后进入下一轮...")
                time.sleep(self.retry_interval)

        print("[SPP][ERROR] 自动连接失败。请检查：脑电是否开机/进入配对、MAC 是否正确、"
              "模块回显里是否有 +ERR；可把 [SPP] 日志发给开发者进一步定位")
        return False, self.configured_port


# ==================== ThinkGear DLL 封装 ====================
class ThinkGearDLL:
    """ThinkGear DLL 封装类"""

    # 波特率枚举
    TG_BAUD_1200 = 1200
    TG_BAUD_2400 = 2400
    TG_BAUD_4800 = 4800
    TG_BAUD_9600 = 9600
    TG_BAUD_57600 = 57600
    TG_BAUD_115200 = 115200

    # 数据格式枚举
    TG_STREAM_PACKETS = 0
    TG_STREAM_FILE_PACKETS = 2

    # 数据类型枚举
    TG_DATA_POOR_SIGNAL = 1
    TG_DATA_ATTENTION = 2
    TG_DATA_MEDITATION = 3
    TG_DATA_RAW = 4
    TG_DATA_DELTA = 5
    TG_DATA_THETA = 6
    TG_DATA_ALPHA1 = 7
    TG_DATA_ALPHA2 = 8
    TG_DATA_BETA1 = 9
    TG_DATA_BETA2 = 10
    TG_DATA_GAMMA1 = 11
    TG_DATA_GAMMA2 = 12

    def __init__(self, dll_path: str):
        """初始化DLL"""
        try:
            if not os.path.exists(dll_path):
                raise FileNotFoundError(f"DLL文件不存在: {dll_path}")

            self.dll = ctypes.WinDLL(dll_path)
            self._setup_functions()
            self.connection_id = -1
            self.connected = False
            print(f"[INFO] DLL加载成功: {dll_path}")
        except Exception as e:
            raise RuntimeError(f"无法加载DLL {dll_path}: {e}")

    def _setup_functions(self):
        """设置DLL函数原型"""
        self.dll.TG_GetNewConnectionId.argtypes = []
        self.dll.TG_GetNewConnectionId.restype = c_int

        self.dll.TG_Connect.argtypes = [c_int, c_char_p, c_int, c_int]
        self.dll.TG_Connect.restype = c_int

        self.dll.TG_ReadPackets.argtypes = [c_int, c_int]
        self.dll.TG_ReadPackets.restype = c_int

        self.dll.TG_GetValueStatus.argtypes = [c_int, c_int]
        self.dll.TG_GetValueStatus.restype = c_int

        self.dll.TG_GetValue.argtypes = [c_int, c_int]
        self.dll.TG_GetValue.restype = c_float

        self.dll.TG_EnableAutoRead.argtypes = [c_int, c_int]
        self.dll.TG_EnableAutoRead.restype = c_int

        self.dll.TG_Disconnect.argtypes = [c_int]
        self.dll.TG_Disconnect.restype = None

        self.dll.TG_FreeConnection.argtypes = [c_int]
        self.dll.TG_FreeConnection.restype = None

    def get_new_connection_id(self):
        """获取新的连接ID"""
        self.connection_id = self.dll.TG_GetNewConnectionId()
        return self.connection_id

    def connect(self, port: str, baudrate: int = TG_BAUD_1200,
                data_format: int = TG_STREAM_PACKETS) -> bool:
        """连接设备"""
        if self.connection_id < 0:
            self.get_new_connection_id()

        print(f"[INFO] 正在连接设备: 端口={port}, 波特率={baudrate}")

        result = self.dll.TG_Connect(
            self.connection_id,
            port.encode('utf-8'),
            baudrate,
            data_format
        )

        if result == 0:
            self.connected = True
            print(f"[SUCCESS] 设备连接成功: {port}")
            return True
        else:
            self.connected = False
            print(f"[ERROR] 设备连接失败，错误代码: {result}")
            return False

    def enable_auto_read(self, enable: int = 1) -> int:
        """启用自动读取"""
        if not self.connected:
            return -1
        return self.dll.TG_EnableAutoRead(self.connection_id, enable)

    def read_packets(self, num_packets: int = 1) -> int:
        """读取数据包"""
        if not self.connected:
            return 0
        return self.dll.TG_ReadPackets(self.connection_id, num_packets)

    def get_value_status(self, data_type: int) -> int:
        """检查数据是否可用"""
        if not self.connected:
            return 0
        return self.dll.TG_GetValueStatus(self.connection_id, data_type)

    def get_value(self, data_type: int) -> float:
        """获取指定类型的值"""
        if not self.connected:
            return 0.0
        return self.dll.TG_GetValue(self.connection_id, data_type)

    def disconnect(self):
        """断开连接"""
        if self.connected and self.connection_id >= 0:
            self.dll.TG_Disconnect(self.connection_id)
            self.connected = False
            print(f"[INFO] 设备已断开连接")

    def free_connection(self):
        """释放连接"""
        if self.connection_id >= 0:
            self.dll.TG_FreeConnection(self.connection_id)
            self.connection_id = -1
            print(f"[INFO] 连接已释放")

    def close(self):
        """关闭连接"""
        self.disconnect()
        self.free_connection()


# ==================== TCP客户端 ====================
class TCPClient:
    """TCP通信客户端，适配新的监控端"""

    def __init__(self, config: dict):
        self.config = config
        self.enable_tcp_send = config.get("enable_tcp_send", True)
        self.monitor_ip = config.get("monitor_ip", "127.0.0.1")
        self.monitor_port = config.get("monitor_port", 8889)
        self.seat_number = str(config.get("seat_number", 1))
        self.device_type = config.get("device_type", "eeg")
        self.reconnect_interval = config.get("reconnect_interval", 5)
        self.send_interval = config.get("send_interval", 5)  # 数据发送间隔(秒)
        self.max_reconnect_attempts = config.get("max_reconnect_attempts", 30)  # 最大重连尝试次数
        self.max_reconnect_interval = config.get("max_reconnect_interval", 30)  # 最大重连间隔(秒)

        self.socket = None
        self.connected = False
        self.running = False
        self.last_send = 0
        self.last_connect_attempt = 0
        self.reconnect_attempts = 0
        self.base_reconnect_interval = self.reconnect_interval  # 基础重连间隔

        # 数据队列，用于缓存要发送的数据
        self.data_queue = queue.Queue(maxsize=1000)

        # 数据窗口缓存：存储最近60秒的数据（每秒一条）
        self.data_window = []  # 存储最近的数据点
        self.data_window_max_size = 60  # 最多存储60条数据（60秒，每秒一条），超出后丢弃最旧的
        self.data_window_lock = threading.Lock()
        self.last_data_timestamp = 0  # 上一条数据的时间戳

        # 消息ID计数器，用于去重和重传
        self.message_id_counter = 0
        self.message_id_lock = threading.Lock()

        # 重传队列 {message_id: {message, timestamp, retry_count}}
        self.retry_queue = {}
        self.retry_queue_lock = threading.Lock()

        # 线程
        self.tcp_thread = None
        self.send_thread = None
        self.retry_thread = None

        # 队列满警告限频（避免刷屏）
        self._last_queue_full_warn = 0

        # socket发送锁，避免采集线程与发送线程同时写socket导致消息交错
        self.send_lock = threading.Lock()

        # 当前佩戴状态（供重连后同步给监控端）
        self.wear_abnormal = False

        print(f"[TCP] 初始化: {self.monitor_ip}:{self.monitor_port}, 座位{self.seat_number}")

    def connect(self) -> bool:
        """连接到监控端"""
        try:
            if self.socket:
                try:
                    self.socket.close()
                except Exception as e:
                    print(f"[TCP] 关闭现有socket失败: {e}")

            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(10.0)  # 设置连接超时

            print(f"[TCP] 正在连接到监控端: {self.monitor_ip}:{self.monitor_port}")
            self.socket.connect((self.monitor_ip, self.monitor_port))
            self.socket.settimeout(5.0)  # 设置数据收发超时

            # 发送初始化消息
            init_msg = {
                'type': 'init',
                'device_type': self.device_type,
                'seat': self.seat_number
            }

            if self._send_json_message(init_msg):
                # 等待监控端的确认响应
                try:
                    # 接收监控端的确认消息
                    self.socket.settimeout(5.0)
                    response = self.socket.recv(1024)
                    if response:
                        try:
                            # 处理可能的多个消息
                            response_str = response.decode('utf-8')
                            messages = response_str.split('#')
                            for msg_str in messages:
                                if msg_str.strip():
                                    response_msg = json.loads(msg_str)
                                    if response_msg.get('type') == 'connected':
                                        self.connected = True
                                        self.last_connect_attempt = time.time()
                                        self.reconnect_attempts = 0  # 重置重连尝试次数
                                        self.reconnect_interval = self.base_reconnect_interval  # 重置重连间隔
                                        print(f"[TCP] 已连接到监控端, 座位{self.seat_number}")
                                        # 重连成功后立即同步当前佩戴状态，避免监控端显示过期状态
                                        self._send_wear_status('abnormal' if self.wear_abnormal else 'normal')
                                        return True
                                    elif response_msg.get('type') == 'error':
                                        error_msg = response_msg.get('message', '未知错误')
                                        print(f"[TCP] 监控端拒绝连接: {error_msg}")
                                        return False
                        except json.JSONDecodeError as e:
                            print(f"[TCP] 解析响应失败: {e}")
                        except Exception as e:
                            print(f"[TCP] 处理响应失败: {e}")
                except socket.timeout:
                    print(f"[TCP] 等待确认响应超时")
                except Exception as e:
                    print(f"[TCP] 接收响应失败: {e}")
                # 没有收到有效的确认响应
                self.connected = False
                print(f"[TCP] 未收到监控端的确认响应")
                return False
            else:
                self.connected = False
                return False

        except socket.timeout:
            print(f"[TCP] 连接超时: {self.monitor_ip}:{self.monitor_port}")
            self.connected = False
            return False
        except ConnectionRefusedError:
            print(f"[TCP] 连接被拒绝: {self.monitor_ip}:{self.monitor_port}")
            self.connected = False
            return False
        except Exception as e:
            print(f"[TCP] 连接监控端失败: {e}")
            self.connected = False
            return False

    def _send_json_message(self, message: dict) -> bool:
        """发送JSON消息，以#结尾"""
        try:
            if not self.socket:
                return False

            # 转换为JSON字符串并添加分隔符
            message_str = json.dumps(message, ensure_ascii=False) + '#'
            message_length = len(message_str.encode('utf-8'))

            # 调试信息
            msg_type = message.get('type', 'unknown')
            if msg_type != 'data' or (msg_type == 'data' and self.reconnect_attempts > 0):
                print(
                    f"[TCP] 发送消息: type={msg_type}, seat={message.get('seat', 'unknown')}, size={message_length} bytes")

            # 加锁，避免采集线程与发送线程同时写同一socket导致消息交错
            with self.send_lock:
                self.socket.sendall(message_str.encode('utf-8'))

            return True

        except socket.timeout:
            print(f"[TCP] 发送消息超时")
            self.connected = False
            return False
        except ConnectionError:
            print(f"[TCP] 连接已断开")
            self.connected = False
            return False
        except Exception as e:
            print(f"[TCP] 发送消息失败: {e}")
            self.connected = False
            return False

    def send_data(self, data_record: dict) -> bool:
        """发送脑电数据到监控端"""
        if not self.enable_tcp_send:
            return False

        # 将数据放入队列，由发送线程处理
        try:
            self.data_queue.put(data_record, block=False)
            return True
        except queue.Full:
            # 限频打印，避免刷屏（每10秒最多一次）
            now_t = time.time()
            if now_t - self._last_queue_full_warn >= 10.0:
                self._last_queue_full_warn = now_t
                print(f"[TCP] 数据队列已满，丢弃数据")
            return False
        except Exception as e:
            print(f"[TCP] 数据入队失败: {e}")
            return False

    def _add_to_data_window(self, data_record: dict):
        """将数据添加到数据窗口缓存（每秒最多一条）"""
        current_time = data_record.get('timestamp', time.time())
        
        # 检查是否已经在当前秒内添加过数据
        if current_time - self.last_data_timestamp >= 1.0:
            with self.data_window_lock:
                # 添加新数据
                self.data_window.append(data_record)
                # 保持窗口大小不超过30条
                if len(self.data_window) > self.data_window_max_size:
                    self.data_window.pop(0)
            
            self.last_data_timestamp = current_time
            return True
        return False

    def _get_data_window(self):
        """获取当前数据窗口的副本"""
        with self.data_window_lock:
            return list(self.data_window)

    def _generate_message_id(self) -> int:
        """生成唯一的消息ID"""
        with self.message_id_lock:
            self.message_id_counter += 1
            return self.message_id_counter

    def send_connection_status(self, status: str, timestamp: float = None, wait_ack: bool = True) -> bool:
        """发送设备连接状态变更信号

        Args:
            status: 状态类型，'disconnected' 或 'reconnected'
            timestamp: 时间戳，默认为当前时间
            wait_ack: 是否等待监控端确认。设备重连流程中应传False，避免监控端异常时阻塞采集线程
        """
        if not self.enable_tcp_send:
            return False

        if timestamp is None:
            timestamp = time.time()

        # 生成消息ID
        message_id = self._generate_message_id()

        # 构建状态消息
        status_msg = {
            'type': 'connection_status',
            'message_id': message_id,
            'seat': self.seat_number,
            'status': status,
            'timestamp': timestamp,
            'device_type': self.device_type
        }

        # 不等待ACK时只发送一次，避免阻塞采集线程
        if not wait_ack:
            success = self._send_json_message(status_msg)
            if success:
                print(f"[TCP] 已发送连接状态信号: {status}, 座位{self.seat_number}, 消息ID={message_id}")
            else:
                print(f"[TCP] 发送连接状态信号失败: {status}, 座位{self.seat_number}, 消息ID={message_id}")
            return success

        # 尝试发送并等待确认，最多重传5次
        max_retries = 100
        retry_delay = 0.5  # 重传间隔（秒）

        for attempt in range(max_retries):
            # 发送消息
            success = self._send_json_message(status_msg)
            if not success:
                print(f"[TCP] 发送连接状态信号失败: {status}, 座位{self.seat_number}, 消息ID={message_id}, 尝试{attempt+1}/{max_retries}")
                time.sleep(retry_delay)
                continue

            print(f"[TCP] 发送连接状态信号成功: {status}, 座位{self.seat_number}, 消息ID={message_id}, 尝试{attempt+1}/{max_retries}")

            # 等待监控端的确认响应
            try:
                # 设置接收超时
                self.socket.settimeout(2.0)
                
                # 接收响应
                response = self.socket.recv(1024)
                if response:
                    try:
                        # 处理可能的多个消息
                        response_str = response.decode('utf-8')
                        messages = response_str.split('#')
                        for msg_str in messages:
                            if msg_str.strip():
                                response_msg = json.loads(msg_str)
                                # 检查是否是我们等待的确认响应
                                if (response_msg.get('type') == 'ack' and
                                    response_msg.get('message_type') == 'connection_status' and
                                    response_msg.get('message_id') == message_id):
                                    print(f"[TCP] 收到监控端确认: {status}, 座位{self.seat_number}, 消息ID={message_id}")
                                    return True
                    except json.JSONDecodeError as e:
                        print(f"[TCP] 解析确认响应失败: {e}")
                    except Exception as e:
                        print(f"[TCP] 处理确认响应失败: {e}")
            except socket.timeout:
                print(f"[TCP] 等待确认响应超时: {status}, 座位{self.seat_number}, 消息ID={message_id}, 尝试{attempt+1}/{max_retries}")
                # 继续下一次重传
            except Exception as e:
                print(f"[TCP] 接收确认响应时出错: {e}")
                # 继续下一次重传

            # 如果不是最后一次尝试，则等待后重传
            if attempt < max_retries - 1:
                time.sleep(retry_delay)

        # 所有重传都失败
        print(f"[TCP] 连接状态信号发送失败，已达到最大重传次数: {status}, 座位{self.seat_number}, 消息ID={message_id}")
        return False

    def _send_wear_status(self, status: str) -> bool:
        """发送设备佩戴状态消息给监控端

        Args:
            status: 'abnormal'（佩戴异常）或 'normal'（佩戴正常）
        """
        if not self.enable_tcp_send:
            return False

        wear_msg = {
            'type': 'wear_status',
            'seat': self.seat_number,
            'status': status,
            'timestamp': time.time(),
            'device_type': self.device_type
        }

        success = self._send_json_message(wear_msg)
        status_text = '佩戴异常' if status == 'abnormal' else '佩戴正常'
        if success:
            print(f"[TCP] 设备佩戴状态已发送: {status_text}, 座位{self.seat_number}")
        else:
            print(f"[TCP] 设备佩戴状态发送失败: {status_text}, 座位{self.seat_number}")
        return success

    def _process_send_queue(self):
        """处理发送队列中的数据"""
        while self.running:
            try:
                # 如果未连接，也要消费队列并写入数据窗口（窗口只滚动保留最新60条），
                # 避免 data_queue 持续积压到上限后丢数据
                if not self.connected:
                    try:
                        while True:
                            data_record = self.data_queue.get_nowait()
                            self._add_to_data_window(data_record)
                    except queue.Empty:
                        pass
                    time.sleep(0.5)
                    continue

                # 从队列获取数据（非阻塞），并添加到数据窗口（每秒最多一条）
                try:
                    while True:
                        try:
                            data_record = self.data_queue.get(block=False)
                            # 添加到数据窗口（自动控制每秒一条）
                            self._add_to_data_window(data_record)
                        except queue.Empty:
                            break
                except Exception as e:
                    print(f"[TCP] 获取队列数据失败: {e}")
                    time.sleep(0.1)
                    continue

                current_time = time.time()

                # 控制发送频率（每60秒发送一次）
                if current_time - self.last_send < self.send_interval:
                    time.sleep(0.1)
                    continue

                # 获取当前数据窗口中的所有数据
                window_data = self._get_data_window()

                if not window_data:
                    self.last_send = current_time
                    print(f"[TCP] 数据窗口为空，跳过发送")
                    continue

                # 构建数据消息，发送数据窗口中的所有数据
                try:
                    data_points = []
                    for record in window_data:
                        data_points.append({
                            'attention': int(record.get('attention', 0)),
                            'meditation': int(record.get('meditation', 0)),
                            'delta': int(record.get('delta', 0)),
                            'theta': int(record.get('theta', 0)),
                            'alpha1': int(record.get('alpha1', 0)),
                            'alpha2': int(record.get('alpha2', 0)),
                            'beta1': int(record.get('beta1', 0)),
                            'beta2': int(record.get('beta2', 0)),
                            'gamma1': int(record.get('gamma1', 0)),
                            'gamma2': int(record.get('gamma2', 0)),
                            'raw_data': int(record.get('raw_data', 0)),
                            'timestamp': record.get('timestamp', time.time())
                        })
                    
                    data_msg = {
                        'type': 'data',
                        'seat': self.seat_number,
                        'data': data_points  # 发送多条数据
                    }
                except Exception as e:
                    print(f"[TCP] 构建数据消息失败: {e}")
                    continue

                success = self._send_json_message(data_msg)
                if success:
                    self.last_send = current_time
                    print(f"[TCP] 数据发送成功: 共 {len(data_points)} 条数据")
                    # 清空数据窗口，准备下一个60秒周期（旧数据不保留，只保留窗口内最新的60条）
                    with self.data_window_lock:
                        self.data_window.clear()
                else:
                    # 发送失败，检查连接状态
                    if not self.connected:
                        print(f"[TCP] 发送失败：连接已断开")
                    else:
                        print(f"[TCP] 发送失败：网络错误")

            except Exception as e:
                print(f"[TCP] 处理发送队列失败: {e}")
                time.sleep(0.5)

    def _process_retry_queue(self):
        """处理重传队列"""
        max_retries = 100
        retry_interval = 0.5  # 重传间隔（秒）
        message_timeout = 10.0  # 消息超时时间（秒）

        while self.running:
            try:
                current_time = time.time()

                with self.retry_queue_lock:
                    # 复制需要重传的消息ID列表
                    message_ids_to_retry = list(self.retry_queue.keys())

                for message_id in message_ids_to_retry:
                    with self.retry_queue_lock:
                        if message_id not in self.retry_queue:
                            continue

                        retry_info = self.retry_queue[message_id]
                        message = retry_info['message']
                        send_time = retry_info['timestamp']
                        retry_count = retry_info['retry_count']

                    # 检查是否超时
                    if current_time - send_time > message_timeout:
                        with self.retry_queue_lock:
                            if message_id in self.retry_queue:
                                del self.retry_queue[message_id]
                        print(f"[TCP] 消息 {message_id} 重传超时，放弃重传")
                        continue

                    # 检查重传次数
                    if retry_count >= max_retries:
                        with self.retry_queue_lock:
                            if message_id in self.retry_queue:
                                self.retry_queue[message_id]['retry_count'] = 0  # 重置重传计数
                                self.retry_queue[message_id]['timestamp'] = current_time  # 重置时间戳
                        print(f"[TCP] 消息 {message_id} 达到最大重传次数 {max_retries}，重置计数继续重传")
                        continue

                    # 检查是否需要重传
                    if current_time - send_time >= retry_interval * (retry_count + 1):
                        # 尝试重传
                        success = self._send_json_message(message)
                        if success:
                            with self.retry_queue_lock:
                                if message_id in self.retry_queue:
                                    del self.retry_queue[message_id]
                            print(f"[TCP] 消息 {message_id} 重传成功，重试次数: {retry_count + 1}")
                        else:
                            # 更新重传次数
                            with self.retry_queue_lock:
                                if message_id in self.retry_queue:
                                    self.retry_queue[message_id]['retry_count'] += 1
                            print(f"[TCP] 消息 {message_id} 重传失败，重试次数: {retry_count + 1}")

                time.sleep(0.1)

            except Exception as e:
                print(f"[TCP] 处理重传队列失败: {e}")
                time.sleep(0.5)

    def start(self):
        """启动TCP客户端"""
        if not self.enable_tcp_send:
            print("[TCP] TCP发送功能已禁用")
            return

        self.running = True

        # 启动TCP线程
        self.tcp_thread = threading.Thread(target=self._tcp_loop, daemon=True)
        self.tcp_thread.start()

        # 启动发送线程
        self.send_thread = threading.Thread(target=self._process_send_queue, daemon=True)
        self.send_thread.start()

        # 启动重传线程
        self.retry_thread = threading.Thread(target=self._process_retry_queue, daemon=True)
        self.retry_thread.start()

        print(f"[TCP] 客户端已启动")

    def stop(self):
        """停止TCP客户端"""
        self.running = False
        self.connected = False

        # 清空队列
        while not self.data_queue.empty():
            try:
                self.data_queue.get_nowait()
            except queue.Empty:
                break

        # 发送断开连接消息
        if self.socket:
            try:
                disconnect_msg = {
                    'type': 'disconnect',
                    'seat': self.seat_number
                }
                # 临时设置连接状态为True以便发送
                temp_connected = self.connected
                self.connected = True
                self._send_json_message(disconnect_msg)
                time.sleep(0.1)
                self.connected = temp_connected
                self.socket.close()
            except:
                pass
            self.socket = None

        print("[TCP] 客户端已停止")

    def _tcp_loop(self):
        """TCP主循环 - 处理连接和重连"""
        print("[TCP] TCP连接线程启动")

        while self.running:
            try:
                # 如果未连接，尝试重连
                if not self.connected:
                    current_time = time.time()
                    if current_time - self.last_connect_attempt >= self.reconnect_interval:
                        print(
                            f"[TCP] 尝试连接到监控端... (尝试 {self.reconnect_attempts + 1}/{self.max_reconnect_attempts})")
                        self.last_connect_attempt = current_time

                        # 尝试连接
                        success = self.connect()

                        if not success:
                            # 连接失败，增加重连尝试次数
                            self.reconnect_attempts += 1

                            # 实现指数退避策略，最大重连间隔为配置值
                            if self.reconnect_attempts < self.max_reconnect_attempts:
                                self.reconnect_interval = min(
                                    self.base_reconnect_interval * (2 ** (self.reconnect_attempts // 3)),
                                    self.max_reconnect_interval)
                                print(f"[TCP] 连接失败，{self.reconnect_interval}秒后重试")
                            else:
                                print(f"[TCP] 达到最大重连尝试次数 ({self.max_reconnect_attempts})，将停止重连")
                                # 暂停一段时间后再继续尝试
                                time.sleep(30)
                                self.reconnect_attempts = 0  # 重置尝试次数

                # 短暂休眠
                time.sleep(1)

            except Exception as e:
                print(f"[TCP] TCP循环异常: {e}")
                self.connected = False
                time.sleep(2)

        print("[TCP] TCP连接线程结束")


# ==================== EEG数据采集器 ====================
class EEGCollector:
    """EEG数据采集器，适配新的TCP通信协议"""

    def __init__(self, config: dict):
        self.config = config
        self.dll_path = config["dll_path"]
        self.port = config["port"]
        # [新增] 蓝牙 SPP 自动连接器（先建立蓝牙连接，再交给 DLL 采集）
        self.spp_connector = SPPAutoConnector(config)
        self.sample_interval = config["sample_interval_ms"] / 1000.0
        self.write_interval = config["write_interval_seconds"]
        self.data_save_path = config["data_save_path"]
        self.baud_rate = config["baud_rate"]
        self.enable_auto_read = config["enable_auto_read"]
        self.enable_connection_check = config["enable_connection_check"]

        self.thinkgear = None
        self.running = False
        self.collection_thread = None
        self.writer_thread = None

        # 数据存储
        self.data_list = []
        self.data_lock = threading.Lock()
        self.last_save_time = time.time()

        # 连接检查
        self.data_record = ""
        self.check_counter = 0
        self.check_threshold = config["connection_check_threshold_seconds"] / self.sample_interval

        # 修改：改为存储最近N秒的数据用于判断
        self.raw_data_window = []  # 存储最近10秒的原始数据
        self.window_max_size = int(10 / self.sample_interval)  # 10秒内的数据点数

        self.last_raw_data = None
        self.last_raw_data_timestamp = 0

        # TCP客户端
        self.tcp_client = TCPClient(config)

        # TCP发送失败限频打印（避免刷屏）
        self._last_tcp_warn_time = 0

        # 设备佩戴异常检测（实时计数，不依赖发送窗口）
        self._consecutive_zero_count = 0  # 连续 attention 和 meditation 都为0的计数
        self._wear_abnormal = False      # 当前是否处于佩戴异常状态

        # 初始化日志记录器
        self._init_logger()

        print(f"[INFO] 采集器初始化完成，座位号: {config.get('seat_number', 1)}")

    def _init_logger(self):
        """初始化日志记录器"""
        try:
            # 创建日志目录
            log_dir = os.path.join(self.data_save_path, "logs")
            os.makedirs(log_dir, exist_ok=True)

            # 生成日志文件名（按日期和座位号）
            today = datetime.datetime.now().strftime("%Y-%m-%d")
            seat_number = self.config.get('seat_number', 1)
            log_file = os.path.join(log_dir, f"client_seat{seat_number}_{today}.log")

            # 配置日志记录器
            self.logger = logging.getLogger(f"EEGClient_Seat{seat_number}")
            self.logger.setLevel(logging.DEBUG)

            # 避免重复添加处理器
            if not self.logger.handlers:
                # 文件处理器（自动轮转，每个文件最大10MB，保留5个备份）
                file_handler = RotatingFileHandler(
                    log_file,
                    maxBytes=10*1024*1024,  # 10MB
                    backupCount=5,
                    encoding='utf-8'
                )
                file_handler.setLevel(logging.DEBUG)

                # 控制台处理器
                console_handler = logging.StreamHandler()
                console_handler.setLevel(logging.INFO)

                # 日志格式
                formatter = logging.Formatter(
                    '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                    datefmt='%H:%M:%S'
                )
                file_handler.setFormatter(formatter)
                console_handler.setFormatter(formatter)

                # 添加处理器
                self.logger.addHandler(file_handler)
                self.logger.addHandler(console_handler)

            self.logger.info(f"日志记录器初始化完成，日志文件: {log_file}")

        except Exception as e:
            print(f"[ERROR] 初始化日志记录器失败: {e}")
            # 创建一个简单的日志记录器作为后备
            self.logger = logging.getLogger(f"EEGClient_Seat{seat_number}")
            self.logger.setLevel(logging.INFO)
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
            self.logger.addHandler(handler)

    def connect(self) -> bool:
        """连接脑电设备"""
        try:
            # [新增] 第一步：用 pyserial 自动发送 AT+SCAN 建立蓝牙 SPP 连接
            ok, spp_port = self.spp_connector.auto_connect()
            if not ok:
                print("[ERROR] 蓝牙 SPP 自动连接失败，无法继续连接脑电设备")
                return False
            if spp_port:
                self.port = spp_port
            print(f"[INFO] 本次使用的采集串口: {self.port}")

            print(f"[INFO] 正在加载DLL: {self.dll_path}")
            self.thinkgear = ThinkGearDLL(self.dll_path)

            # 选择波特率
            if self.baud_rate == 1200:
                baudrate = ThinkGearDLL.TG_BAUD_1200
            elif self.baud_rate == 2400:
                baudrate = ThinkGearDLL.TG_BAUD_2400
            elif self.baud_rate == 4800:
                baudrate = ThinkGearDLL.TG_BAUD_4800
            elif self.baud_rate == 9600:
                baudrate = ThinkGearDLL.TG_BAUD_9600
            elif self.baud_rate == 57600:
                baudrate = ThinkGearDLL.TG_BAUD_57600
            elif self.baud_rate == 115200:
                baudrate = ThinkGearDLL.TG_BAUD_115200
            else:
                print(f"[WARNING] 不支持的波特率 {self.baud_rate}，使用默认值1200")
                baudrate = ThinkGearDLL.TG_BAUD_1200

            if self.thinkgear.connect(self.port, baudrate=baudrate):
                if self.enable_auto_read:
                    err_code = self.thinkgear.enable_auto_read(1)
                    if err_code < 0:
                        print(f"[WARNING] 启用自动读取失败，错误代码: {err_code}")
                return True
            return False

        except Exception as e:
            print(f"[ERROR] 连接设备失败: {e}")
            return False

    def start_collection(self):
        """开始采集数据"""
        if not self.thinkgear or not self.thinkgear.connected:
            print("[ERROR] 设备未连接，请先调用connect()")
            return False

        self.running = True

        # 启动TCP客户端
        self.tcp_client.start()

        # 启动采集线程
        self.collection_thread = threading.Thread(target=self._collection_loop, daemon=True)
        self.collection_thread.start()

        # 启动写入线程
        self.writer_thread = threading.Thread(target=self._write_loop, daemon=True)
        self.writer_thread.start()

        print(f"[INFO] 开始采集数据，采样间隔={self.sample_interval * 1000}ms")
        print(f"[INFO] 按 Ctrl+C 停止采集")
        print("-" * 50)
        return True

    def stop_collection(self):
        """停止采集数据"""
        if not self.running:
            return

        self.running = False

        # 停止TCP客户端
        self.tcp_client.stop()

        # 等待线程结束
        if self.collection_thread:
            self.collection_thread.join(timeout=2.0)
        if self.writer_thread:
            self.writer_thread.join(timeout=2.0)

        if self.thinkgear:
            self.thinkgear.close()

        # 保存剩余数据
        with self.data_lock:
            remaining_data = self.data_list.copy()
            self.data_list.clear()

        if remaining_data:
            self._save_data(remaining_data, "final")

        print("[INFO] 数据采集已停止")

    def _collection_loop(self):
        """数据采集循环"""
        packets_read = 0
        last_print_time = time.time()

        # 修改：添加统计变量
        consecutive_same_count = 0  # 连续相同数据计数
        last_10s_raw_data = []  # 存储最近10秒的原始数据
        max_data_points = int(10 / self.sample_interval)  # 10秒内的数据点数

        while self.running:
            try:
                # 读取数据包
                self.thinkgear.read_packets(1)

                # 获取当前时间
                current_time = datetime.datetime.now().time()
                formatted_time = current_time.strftime("%H:%M:%S.%f")[:-3]
                timestamp = time.time()

                # 获取各种数据
                attention = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_ATTENTION))
                meditation = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_MEDITATION))
                delta = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_DELTA))
                theta = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_THETA))
                alpha1 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_ALPHA1))
                alpha2 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_ALPHA2))
                beta1 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_BETA1))
                beta2 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_BETA2))
                gamma1 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_GAMMA1))
                gamma2 = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_GAMMA2))
                raw_data = int(self.thinkgear.get_value(ThinkGearDLL.TG_DATA_RAW))

                # ========== 修改：10秒数据窗口检测逻辑 ==========
                # 将当前原始数据添加到窗口
                self.raw_data_window.append(raw_data)

                # 检查窗口是否已满（即已经收集了10秒的数据）
                if len(self.raw_data_window) == self.window_max_size:
                    # 检查窗口中所有数据是否相同
                    first_value = self.raw_data_window[0]
                    all_same = all(x == first_value for x in self.raw_data_window)

                    if all_same:
                        print(f"[ERROR] 检测到10秒内所有原始数据相同，可能设备连接异常")

                        # 清空窗口，避免重复触发
                        self.raw_data_window.clear()

                        # 触发设备重新连接流程
                        self._reconnect_device()

                        # 重新连接后，跳过本次循环
                        continue
                # 更新上一次数据和时间戳（用于其他可能的用途）
                self.last_raw_data = raw_data
                self.last_raw_data_timestamp = timestamp

                # 构建数据记录
                data_record = {
                    'timestamp': timestamp,
                    'formatted_time': formatted_time,
                    'attention': attention,
                    'meditation': meditation,
                    'delta': delta,
                    'theta': theta,
                    'alpha1': alpha1,
                    'alpha2': alpha2,
                    'beta1': beta1,
                    'beta2': beta2,
                    'gamma1': gamma1,
                    'gamma2': gamma2,
                    'raw_data': raw_data
                }

                # 发送数据到监控端
                if self.tcp_client.enable_tcp_send:
                    success = self.tcp_client.send_data(data_record)
                    if success:
                        # 不在这里打印，由TCP客户端打印
                        pass
                    else:
                        # 限频打印，避免刷屏（每10秒最多一次）
                        now_t = time.time()
                        if now_t - self._last_tcp_warn_time >= 10.0:
                            self._last_tcp_warn_time = now_t
                            print(f"[DATA] TCP发送队列已满或未连接")

                    # 设备佩戴异常检测（实时，基于每条采集数据）
                    if attention == 0 and meditation == 0:
                        self._consecutive_zero_count += 1
                        if self._consecutive_zero_count >= 10 and not self._wear_abnormal:
                            self._wear_abnormal = True
                            self.tcp_client.wear_abnormal = True
                            print(f"[WARNING] 检测到连续{self._consecutive_zero_count}条数据注意力和放松度为0，设备佩戴异常")
                            if self.tcp_client.connected:
                                self.tcp_client._send_wear_status('abnormal')
                            else:
                                print("[TCP] 当前未连接监控端，佩戴异常状态将在重连后同步")
                    else:
                        if self._wear_abnormal:
                            self._wear_abnormal = False
                            self.tcp_client.wear_abnormal = False
                            print(f"[INFO] 注意力({attention})或放松度({meditation})恢复正常，设备佩戴正常")
                            if self.tcp_client.connected:
                                self.tcp_client._send_wear_status('normal')
                        self._consecutive_zero_count = 0

                # 保存到本地列表
                with self.data_lock:
                    self.data_list.append(data_record)

                # 每秒显示一次数据
                current_time = time.time()
                if current_time - last_print_time >= 1.0:
                    print(f"[DATA] {formatted_time} - "
                          f"注意力: {attention:3d}, 放松度: {meditation:3d}, "
                          f"采集数: {packets_read + 1:6d}")
                    last_print_time = current_time

                # 连接检查
                if self.enable_connection_check:
                    self.check_counter += 1
                    if self.check_counter >= self.check_threshold:
                        current_data_record = f"{attention},{meditation},{delta},{theta},{alpha1}," \
                                              f"{alpha2},{beta1},{beta2},{gamma1},{gamma2}"

                        if current_data_record == self.data_record:
                            print(f"[WARNING] {self.port} 连接可能已断开，数据无变化")
                            # 尝试重新连接设备
                            print(f"[INFO] 尝试重新连接设备...")
                            self._reconnect_device()
                        else:
                            self.data_record = current_data_record
                        self.check_counter = 0

                packets_read += 1

                # 控制采样频率
                time.sleep(self.sample_interval)

            except Exception as e:
                print(f"[ERROR] 采集数据时出错: {e}")
                time.sleep(1)

    def _write_loop(self):
        """数据写入循环 - 按时间间隔保存"""
        print(f"[INFO] 写入线程已启动，按 {self.write_interval} 秒间隔保存数据")

        while self.running:
            try:
                current_time = time.time()

                # 检查是否达到保存时间间隔
                if current_time - self.last_save_time >= self.write_interval:
                    # 复制数据并清空列表
                    with self.data_lock:
                        if self.data_list:
                            start_time = self.data_list[0]['formatted_time'].replace(':', '').replace('.', '')[:6]
                            end_time = self.data_list[-1]['formatted_time'].replace(':', '').replace('.', '')[:6]
                            time_range = f"{start_time}_{end_time}"

                            data_to_save = self.data_list.copy()
                            self.data_list.clear()
                            self.last_save_time = current_time
                        else:
                            data_to_save = []
                            self.last_save_time = current_time

                    # 保存数据
                    if data_to_save:
                        self._save_data(data_to_save, time_range)

                time.sleep(1)

            except Exception as e:
                print(f"[ERROR] 写入数据时出错: {e}")
                time.sleep(1)

    def _reconnect_device(self):
        """设备重新连接流程"""
        print("[INFO] 开始设备重新连接流程...")
        if hasattr(self, 'logger'):
            self.logger.warning("开始设备重新连接流程")

        # 发送断开连接信号（不等待ACK，避免监控端异常时阻塞设备重连流程）
        if self.tcp_client and self.tcp_client.connected:
            success = self.tcp_client.send_connection_status('disconnected', wait_ack=False)
            if hasattr(self, 'logger'):
                if success:
                    self.logger.info("发送设备断开连接信号成功")
                else:
                    self.logger.error("发送设备断开连接信号失败")

        # 断开当前连接
        if self.thinkgear:
            try:
                self.thinkgear.close()
                print("[INFO] 已断开现有连接")
                if hasattr(self, 'logger'):
                    self.logger.info("已断开现有设备连接")
                # 留出时间让串口/连接句柄真正释放，避免重新连接时端口被占用
                time.sleep(0.5)
            except Exception as e:
                print(f"[ERROR] 断开连接时出错: {e}")
                if hasattr(self, 'logger'):
                    self.logger.error(f"断开连接时出错: {e}")

        # [新增] 设备掉线时蓝牙 SPP 链路通常也已断开，先尝试重新建立 SPP 连接
        # 这里只重试 1 次，避免设备重连流程耗时过长；失败也继续尝试直接打开串口
        print("[INFO] 尝试重新建立蓝牙 SPP 连接...")
        ok, spp_port = self.spp_connector.auto_connect(max_attempts=1)
        if ok and spp_port:
            self.port = spp_port
            print(f"[INFO] 蓝牙 SPP 已就绪，采集串口: {self.port}")
            if hasattr(self, 'logger'):
                self.logger.info(f"蓝牙 SPP 已就绪，采集串口: {self.port}")
        else:
            print("[WARNING] 蓝牙 SPP 重新连接未成功，仍继续尝试直接连接采集串口")
            if hasattr(self, 'logger'):
                self.logger.warning("蓝牙 SPP 重新连接未成功，仍继续尝试直接连接采集串口")

        # 重置数据重复性判断变量
        self.last_raw_data = None
        self.last_raw_data_timestamp = 0

        # 尝试重新连接
        max_reconnect_attempts = 100
        reconnect_delay = 2  # 秒

        for attempt in range(1, max_reconnect_attempts + 1):
            print(f"[INFO] 尝试重新连接设备... (尝试 {attempt}/{max_reconnect_attempts})")
            if hasattr(self, 'logger'):
                self.logger.info(f"尝试重新连接设备... (尝试 {attempt}/{max_reconnect_attempts})")

            try:
                # 重新初始化ThinkGearDLL
                self.thinkgear = ThinkGearDLL(self.dll_path)

                # 选择波特率
                if self.baud_rate == 1200:
                    baudrate = ThinkGearDLL.TG_BAUD_1200
                elif self.baud_rate == 2400:
                    baudrate = ThinkGearDLL.TG_BAUD_2400
                elif self.baud_rate == 4800:
                    baudrate = ThinkGearDLL.TG_BAUD_4800
                elif self.baud_rate == 9600:
                    baudrate = ThinkGearDLL.TG_BAUD_9600
                elif self.baud_rate == 57600:
                    baudrate = ThinkGearDLL.TG_BAUD_57600
                elif self.baud_rate == 115200:
                    baudrate = ThinkGearDLL.TG_BAUD_115200
                else:
                    print(f"[WARNING] 不支持的波特率 {self.baud_rate}，使用默认值1200")
                    baudrate = ThinkGearDLL.TG_BAUD_1200

                # 尝试连接
                if self.thinkgear.connect(self.port, baudrate=baudrate):
                    if self.enable_auto_read:
                        err_code = self.thinkgear.enable_auto_read(1)
                        if err_code < 0:
                            print(f"[WARNING] 启用自动读取失败，错误代码: {err_code}")
                            if hasattr(self, 'logger'):
                                self.logger.warning(f"启用自动读取失败，错误代码: {err_code}")
                    print("[SUCCESS] 设备重新连接成功，恢复数据采集")
                    if hasattr(self, 'logger'):
                        self.logger.info("设备重新连接成功，恢复数据采集")

                    # 重置连接检测状态，避免刚重连就被误判为“数据无变化”
                    self.data_record = ""
                    self.check_counter = 0
                    self.last_raw_data = None
                    self.last_raw_data_timestamp = 0

                    # 发送重新连接信号
                    if self.tcp_client and self.tcp_client.connected:
                        success = self.tcp_client.send_connection_status('reconnected', wait_ack=False)
                        if hasattr(self, 'logger'):
                            if success:
                                self.logger.info("发送设备重新连接信号成功")
                            else:
                                self.logger.error("发送设备重新连接信号失败")
                    return True
                else:
                    print(f"[ERROR] 重新连接失败，{reconnect_delay}秒后重试")
                    if hasattr(self, 'logger'):
                        self.logger.error(f"重新连接失败，{reconnect_delay}秒后重试")
                    # 释放本次失败的连接ID，避免多次重试耗尽SDK连接槽
                    try:
                        self.thinkgear.close()
                    except Exception:
                        pass
                    time.sleep(reconnect_delay)
            except Exception as e:
                print(f"[ERROR] 重新连接过程中出错: {e}")
                if hasattr(self, 'logger'):
                    self.logger.error(f"重新连接过程中出错: {e}")
                try:
                    if self.thinkgear:
                        self.thinkgear.close()
                except Exception:
                    pass
                time.sleep(reconnect_delay)

        print(f"[ERROR] 达到最大重新连接尝试次数 ({max_reconnect_attempts})，连接失败")
        if hasattr(self, 'logger'):
            self.logger.error(f"达到最大重新连接尝试次数 ({max_reconnect_attempts})，连接失败")
        return False

    def _save_data(self, data_list, time_range: str = "final"):
        """保存数据到CSV文件"""
        if not isinstance(data_list, list) or not data_list:
            return

        # 创建保存目录
        today = datetime.datetime.now().strftime("%Y_%m_%d")
        save_dir = os.path.join(self.data_save_path, today)
        os.makedirs(save_dir, exist_ok=True)

        # 生成文件名
        current_time = datetime.datetime.now().strftime("%H%M%S")
        filename = os.path.join(save_dir, f"seat_{self.config.get('seat_number', 1)}_{current_time}_{time_range}.csv")

        try:
            # 检查文件是否存在，决定是否写入表头
            write_header = not os.path.exists(filename)

            with open(filename, 'a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)

                if write_header:
                    headers = [
                        '时间', '注意力', '放松度', 'Delta', 'Theta',
                        'Alpha1', 'Alpha2', 'Beta1', 'Beta2', 'Gamma1', 'Gamma2',
                        '原始数据', '时间戳'
                    ]
                    writer.writerow(headers)

                # 写入数据
                for data in data_list:
                    row = [
                        data['formatted_time'],
                        data['attention'],
                        data['meditation'],
                        data['delta'],
                        data['theta'],
                        data['alpha1'],
                        data['alpha2'],
                        data['beta1'],
                        data['beta2'],
                        data['gamma1'],
                        data['gamma2'],
                        data['raw_data'],
                        data['timestamp']
                    ]
                    writer.writerow(row)

            print(f"[INFO] 数据已保存到: {filename} (共{len(data_list)}条记录)")

        except Exception as e:
            print(f"[ERROR] 保存文件时出错: {e}")


# ==================== 主程序 ====================
def main(config_path='eeg_config.ini'):
    print("=" * 60)
    print("EEG单设备数据采集系统")
    print("=" * 60)

    # 加载配置文件
    config = ConfigManager.load_config(config_path)

    # [新增] 打印蓝牙自动连接信息，方便机房调试确认每台机器绑定的MAC
    print(f"[INFO] 蓝牙自动连接: {'开启' if config.get('enable_spp_auto', True) else '关闭'}, "
          f"脑电MAC={config.get('bt_mac', '')}")

    # 加载配置完成，开始初始化采集器

    # 创建采集器
    try:
        collector = EEGCollector(config)

        # 设置信号处理
        def signal_handler(sig, frame):
            print("\n[INFO] 收到停止信号，正在停止采集...")
            collector.stop_collection()
            print("[INFO] 程序已停止")
            sys.exit(0)

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        # 连接设备
        print(f"\n[INFO] 正在连接设备({config['port']})...")
        if collector.connect():
            print("[INFO] 连接成功，开始采集数据...")
            collector.start_collection()

            # 保持运行
            try:
                while collector.running:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        else:
            print("[ERROR] 设备连接失败")

    except Exception as e:
        print(f"[ERROR] 程序运行出错: {e}")
    finally:
        if 'collector' in locals():
            collector.stop_collection()


def create_default_config():
    """创建默认配置文件"""
    config = ConfigManager.DEFAULT_CONFIG.copy()
    ConfigManager.save_config(config)
    print("[INFO] 已创建默认配置文件 eeg_config.ini")
    print("[INFO] 请修改配置文件中的参数，然后重新运行程序")


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description="EEG单设备数据采集系统")
    parser.add_argument('--config', type=str, default='eeg_config.ini', help='配置文件路径')
    parser.add_argument('--create-config', action='store_true', help='创建默认配置文件')

    args = parser.parse_args()

    if args.create_config:
        create_default_config()
    else:
        ConfigManager.DEFAULT_CONFIG = ConfigManager.load_config(args.config)
        main(args.config)