#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
皮肤电手环数据采集模块 - 稳定发送版
版本: 2.1.0
说明: 批量发送 / TCP粘包保护 / 断线补发 / 心跳加固
"""

import serial
import time
import os
import csv
import threading
import configparser
import queue
import socket
import json
import traceback
import signal
import sys
import serial.tools.list_ports

# ==================== 全局变量 ====================
CONFIG_FILE = 'config.ini'
log_queue = queue.Queue(maxsize=2000)
recent_data_cache = []  # 缓存最近一分钟的数据（每秒一条）
cache_lock = threading.Lock()
last_cache_second = None  # 记录上一秒的时间戳

# ---------- 发送优化配置 ----------
SEND_BATCH_SIZE = 60          # 每批发送条数（最近一分钟，每秒一条）
SEND_INTERVAL = 30             # 批量发送间隔（秒）
MAX_SEND_RETRY = 3             # 单批最大重试次数
SEND_QUEUE_MAX = 2000          # 发送队列上限

send_queue = queue.Queue(maxsize=SEND_QUEUE_MAX)
pending_resend_data = []       # 断线后待补发数据
last_send_time = 0
send_retry_count = 0
# --------------------------------

stop_event = threading.Event()
feedback_stop_event = threading.Event()

ser = None
file_path = ""
save_path = ""
monitor_ip = ""
monitor_port = 8888
student_seat_number = ""

connected_to_monitor = False
tcp_client = None

device_reconnect_attempts = 0
max_device_reconnect_attempts = 3
device_error_reported = False

# ---------- 设备连接状态检测 ----------
DEVICE_TIMEOUT = 5               # 超过5秒未收到有效数据，判定设备断开
device_connected = True          # 设备当前是否连接（初始假定为连接）
last_data_time = 0               # 最后一次成功解析数据的时间
device_status_pending = None     # 待上报的设备状态（"connected"/"disconnected"）

config_params = {
    'monitor_ip': '',
    'monitor_port': 8888,
    'student_seat_number': '',
    'serial_port': '',
    'baudrate': 115200,
    'student_id': '',
    'save_path': '',
    'alert_time': 60
}

# ==================== 日志函数 ====================
def log(message):
    try:
        if not log_queue.full():
            log_queue.put_nowait(message)
        else:
            try:
                log_queue.get_nowait()
                log_queue.put_nowait(message)
            except queue.Empty:
                log_queue.put_nowait(message)

        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        line = f"{ts} - {message}\n"
        print(line, end='')

        with open('log.txt', 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception as e:
        try:
            with open('log.txt', 'a', encoding='utf-8') as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} - 日志记录出错: {e}\n")
        except:
            pass

# ==================== 配置文件 ====================
def read_config():
    global config_params, monitor_ip, monitor_port, student_seat_number, save_path

    config = configparser.ConfigParser()
    if not os.path.exists(CONFIG_FILE):
        log("配置文件不存在，使用默认配置")
        return False

    try:
        config.read(CONFIG_FILE, encoding='utf-8')
        settings = config['Settings']

        config_params['monitor_ip'] = settings.get('monitor_ip', '')
        config_params['monitor_port'] = int(settings.get('monitor_port', 8888))
        config_params['student_seat_number'] = settings.get('student_seat_number', '')
        config_params['serial_port'] = settings.get('serial_port', '')
        config_params['baudrate'] = int(settings.get('baudrate', 115200))
        config_params['student_id'] = settings.get('student_id', '')
        config_params['save_path'] = settings.get('save_path', '')
        config_params['alert_time'] = int(settings.get('alert_time', 60))

        monitor_ip = config_params['monitor_ip']
        monitor_port = config_params['monitor_port']
        student_seat_number = config_params['student_seat_number']
        save_path = config_params['save_path']

        log("配置文件读取成功")
        return True
    except Exception as e:
        log(f"读取配置失败: {e}")
        return False

# ==================== 数据解析 ====================
def parse_data_packet(packet):
    if len(packet) != 19:
        raise ValueError("数据包长度错误")
    if packet[0] != 0xFA or packet[-1] != 0xAF:
        raise ValueError("帧头或帧尾错误")

    checksum = sum(packet[1:-2]) & 0xFF
    if checksum != packet[-2]:
        raise ValueError("校验和错误")

    def to_signed(val):
        return val - 65536 if val > 32767 else val

    gsr = (packet[1] << 8) | packet[2]

    ax = to_signed((packet[3] << 8) | packet[4]) / 32768 * 2
    ay = to_signed((packet[5] << 8) | packet[6]) / 32768 * 2
    az = to_signed((packet[7] << 8) | packet[8]) / 32768 * 2

    gx = to_signed((packet[9] << 8) | packet[10]) / 32768 * 250
    gy = to_signed((packet[11] << 8) | packet[12]) / 32768 * 250
    gz = to_signed((packet[13] << 8) | packet[14]) / 32768 * 250

    hr = packet[15] if packet[15] <= 200 else 0
    spo2 = packet[16] if 50 <= packet[16] <= 100 else 0

    return {
        "GSR": gsr,
        "加速度X": ax,
        "加速度Y": ay,
        "加速度Z": az,
        "陀螺仪X": gx,
        "陀螺仪Y": gy,
        "陀螺仪Z": gz,
        "心率": hr,
        "血氧": spo2
    }

# ==================== 文件操作 ====================
def update_file_path():
    global file_path
    if not save_path:
        return False
    os.makedirs(save_path, exist_ok=True)

    fname = f"{config_params['student_id'] or student_seat_number}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    file_path = os.path.join(save_path, fname)

    with open(file_path, 'w', newline='', encoding='utf-8') as f:
        csv.writer(f).writerow(
            ["时间", "GSR", "加速度X", "加速度Y", "加速度Z",
             "陀螺仪X", "陀螺仪Y", "陀螺仪Z", "心率", "血氧"]
        )
    log(f"数据文件已创建: {file_path}")
    return True

def flush_buffer_to_file(buf):
    if not buf or not file_path:
        return
    with open(file_path, 'a', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        for d in buf:
            w.writerow([
                d["时间"], d["GSR"], d["加速度X"], d["加速度Y"], d["加速度Z"],
                d["陀螺仪X"], d["陀螺仪Y"], d["陀螺仪Z"], d["心率"], d["血氧"]
            ])
    buf.clear()

# ==================== 串口连接 ====================
def connect_serial_port(port, baudrate):
    global ser
    if ser and ser.is_open:
        ser.close()
        time.sleep(0.1)
    try:
        ser = serial.Serial(port, baudrate, timeout=1)
        ser.read(1)
        log(f"串口连接成功: {port}")
        return True
    except Exception as e:
        log(f"串口连接失败: {e}")
        return False

# ==================== TCP客户端（稳定版） ====================
class TCPSocketClient:
    def __init__(self, host, port, seat_number, student_id=""):
        self.host = host
        self.port = port
        self.seat_number = seat_number
        self.student_id = student_id
        self.socket = None
        self.connected = False
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.last_heartbeat = time.time()
        self.connection_broken = False
        self.init_sent = False

    def connect(self):
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(5)
            self.socket.connect((self.host, self.port))
            self.socket.setblocking(False)

            # 连接成功，但不立即发送init消息，等待收集到数据后再发送
            self.connected = True
            self.connection_broken = False
            self.init_sent = False
            threading.Thread(target=self._heartbeat, daemon=True).start()
            threading.Thread(target=self._receive, daemon=True).start()
            log(f"TCP连接成功，座位号: {self.seat_number}，等待收集数据后发送init消息")
            return True
        except Exception as e:
            log(f"TCP连接失败: {e}")
            return False

    def send_init_message(self):
        try:
            if not self.socket or not self.connected:
                return False
            
            init_data = {
                "type": "init",
                "seat_number": str(self.seat_number),
                "student_id": self.student_id
            }
            
            if self._send_message(init_data):
                self.init_sent = True
                log(f"已发送init消息，座位号: {self.seat_number}, 学号: {self.student_id}")
                return True
            else:
                log("init消息发送失败")
                return False
        except Exception as e:
            log(f"发送init消息时出错: {e}")
            return False

    def _send_message(self, msg):
        try:
            body = json.dumps(msg, separators=(',', ':')).encode()
            packet = f"{len(body)}:".encode() + body + b'#'
            with self.lock:
                if not self.socket:
                    return False
                self.socket.sendall(packet)
            log(f"发送消息成功: {msg['type']}")  # 添加日志
            return True
        except Exception as e:
            log(f"发送消息失败: {e}")
            self.connection_broken = True
            return False

    def send_batch_data(self, data_list):
        return self._send_message({
            "type": "physiological_data_batch",
            "seat_number": self.seat_number,
            "count": len(data_list),
            "data": data_list,
            "timestamp": time.strftime('%Y-%m-%d %H:%M:%S')
        })

    def send_device_status(self, status):
        """上报设备连接状态：connected / disconnected"""
        return self._send_message({
            "type": "device_status",
            "status": status,
            "seat_number": str(self.seat_number),
            "timestamp": time.strftime('%Y-%m-%d %H:%M:%S')
        })

    def _heartbeat(self):
        while not self.stop_event.is_set() and self.connected:
            if time.time() - self.last_heartbeat > 10:
                if not self._send_message({
                    "type": "heartbeat",
                    "seat_number": self.seat_number,
                    "timestamp": time.strftime('%Y-%m-%d %H:%M:%S')
                }):
                    self.connection_broken = True
                    break
                self.last_heartbeat = time.time()
            time.sleep(1)

    def _receive(self):
        buf = b""
        while not self.stop_event.is_set() and self.connected:
            try:
                chunk = self.socket.recv(4096)
                if not chunk:
                    self.connection_broken = True
                    break
                buf += chunk

                while True:
                    idx = buf.find(b':')
                    if idx == -1:
                        break
                    try:
                        length = int(buf[:idx])
                    except:
                        buf = buf[idx+1:]
                        continue

                    total = idx + 1 + length + 1
                    if len(buf) < total:
                        break

                    if buf[total-1:total] != b'#':
                        buf = buf[total:]
                        continue

                    try:
                        msg = json.loads(buf[idx+1:idx+1+length])
                        if msg.get("type") == "solved":
                            global device_error_reported
                            device_error_reported = False
                    except:
                        pass

                    buf = buf[total:]
            except BlockingIOError:
                time.sleep(0.01)
            except:
                self.connection_broken = True
                break

    def disconnect(self):
        self.stop_event.set()
        if self.socket:
            self.socket.close()
        self.connected = False

# ==================== 数据采集线程 ====================
def collect_data():
    global ser, device_reconnect_attempts, device_error_reported
    global recent_data_cache, last_cache_second
    global device_connected, last_data_time, device_status_pending

    buf = []
    raw = bytearray()
    last_write = time.time()
    last_batch_send = time.time()  # 上次批量发送时间
    last_data_time = time.time()   # 启动时先假定设备在线，超时后会被判定断开

    while not stop_event.is_set():
        try:
            if not ser or not ser.is_open:
                time.sleep(1)
                continue

            if ser.in_waiting:
                raw.extend(ser.read(ser.in_waiting))

            while len(raw) >= 19:
                if raw[0] != 0xFA:
                    raw.pop(0)
                    continue
                if raw[18] != 0xAF:
                    raw.pop(0)
                    continue

                pkt = bytes(raw[:19])
                raw = raw[19:]

                try:
                    data = parse_data_packet(pkt)
                    current_time = time.strftime('%Y-%m-%d %H:%M:%S')
                    data["时间"] = current_time
                    buf.append(data)

                    # 收到有效数据，刷新时间；若此前判定断开则标记为重新连接
                    last_data_time = time.time()
                    if not device_connected:
                        device_connected = True
                        device_status_pending = "connected"
                        log("设备重新连接，恢复向监控端发送数据")

                    # 每秒只缓存一条数据
                    current_second = current_time[-2:]  # 获取秒部分
                    if current_second != last_cache_second:
                        with cache_lock:
                            recent_data_cache.append(data.copy())  # 复制数据，避免引用问题
                            last_cache_second = current_second
                            
                            # 保持缓存大小不超过60条
                            if len(recent_data_cache) > SEND_BATCH_SIZE:
                                recent_data_cache.pop(0)
                    
                    # 如果TCP已连接但还没有发送init消息，现在发送
                    if tcp_client and tcp_client.connected and not tcp_client.init_sent:
                        tcp_client.send_init_message()
                    
                    device_error_reported = False
                except Exception as e:
                    log(f"解析失败: {e}")

            # 设备断开检测：超过 DEVICE_TIMEOUT 秒未收到有效数据
            if device_connected and time.time() - last_data_time > DEVICE_TIMEOUT:
                device_connected = False
                device_status_pending = "disconnected"
                with cache_lock:
                    recent_data_cache.clear()  # 清空旧缓存，避免发送过期数据
                log(f"超过{DEVICE_TIMEOUT}秒未收到设备数据，判定设备断开，暂停向监控端发送数据")

            # 有设备状态变化时优先上报（TCP未连接则保留，待连接恢复后补发）
            if device_status_pending and tcp_client and tcp_client.connected:
                if tcp_client.send_device_status(device_status_pending):
                    log(f"已向监控端上报设备状态: {device_status_pending}")
                    device_status_pending = None

            # 每30秒发送批量数据
            current_time = time.time()
            if current_time - last_batch_send >= SEND_INTERVAL:
                if not device_connected:
                    # 设备已断开，停止发送数据
                    log("设备已断开，跳过本次批量数据发送")
                else:
                    with cache_lock:
                        # 过滤出前一分钟内的数据
                        one_minute_ago = time.time() - 60
                        recent_minute_data = []

                        for data_item in recent_data_cache:
                            data_time_str = data_item.get("时间")
                            if data_time_str:
                                try:
                                    data_time = time.mktime(time.strptime(data_time_str, '%Y-%m-%d %H:%M:%S'))
                                    if data_time >= one_minute_ago:
                                        recent_minute_data.append(data_item)
                                except:
                                    pass

                        # 只要有数据就发送（取最新的数据，最多60条）
                        if recent_minute_data:
                            batch_data = recent_minute_data[-SEND_BATCH_SIZE:]  # 取最近的60条
                            if not send_queue.full():
                                send_queue.put_nowait({
                                    "type": "physiological_data_batch",
                                    "data": batch_data,
                                    "count": len(batch_data),
                                    "timestamp": time.strftime('%Y-%m-%d %H:%M:%S')
                                })
                            log(f"已发送批量数据，共{len(batch_data)}条（前一分钟内的数据）")
                            # 显示批量数据的具体内容
                            for i, data_item in enumerate(batch_data):
                                log(f"  数据[{i+1}]: {data_item}")
                            # 清空已发送的数据
                            recent_data_cache = recent_minute_data[-SEND_BATCH_SIZE:]
                        else:
                            log("没有新数据可发送")
                last_batch_send = current_time

            if time.time() - last_write >= 1:
                flush_buffer_to_file(buf)
                last_write = time.time()

            time.sleep(0.001)
        except Exception as e:
            log(f"采集异常: {e}")

    flush_buffer_to_file(buf)

# ==================== 数据发送线程（核心） ====================
def data_sender_loop():
    global last_send_time, send_retry_count, pending_resend_data

    batch = []
    while not stop_event.is_set():
        try:
            # 从队列获取数据
            try:
                item = send_queue.get_nowait()
                
                # 检查是否是批量数据
                if isinstance(item, dict) and item.get("type") == "physiological_data_batch":
                    batch_data = item.get("data", [])
                    if batch_data:
                        # 直接发送批量数据
                        if tcp_client and tcp_client.connected:
                            if tcp_client.send_batch_data(batch_data):
                                log(f"批量数据发送成功，{len(batch_data)}条")
                                # 显示发送的具体数据内容
                                for i, data_item in enumerate(batch_data):
                                    log(f"  发送数据[{i+1}]: {data_item}")
                                send_retry_count = 0
                            else:
                                send_retry_count += 1
                                if send_retry_count >= MAX_SEND_RETRY:
                                    pending_resend_data.extend(batch_data)
                                    log(f"批量数据发送失败，已加入重发队列")
                        else:
                            pending_resend_data.extend(batch_data)
                            log("TCP未连接，批量数据已加入重发队列")
                else:
                    # 原有逻辑处理单条数据
                    batch.append(item)
            except queue.Empty:
                pass

            # 处理原有批量发送逻辑（单条数据）
            now = time.time()
            if batch and (len(batch) >= SEND_BATCH_SIZE or now - last_send_time >= SEND_INTERVAL):
                if tcp_client and tcp_client.connected:
                    if tcp_client.send_batch_data(batch):
                        batch.clear()
                        send_retry_count = 0
                        last_send_time = now
                    else:
                        send_retry_count += 1
                        if send_retry_count >= MAX_SEND_RETRY:
                            pending_resend_data.extend(batch)
                            batch.clear()
                else:
                    pending_resend_data.extend(batch)
                    batch.clear()

            # 处理重发数据
            if pending_resend_data and tcp_client and tcp_client.connected:
                resend = pending_resend_data[:SEND_BATCH_SIZE]
                if tcp_client.send_batch_data(resend):
                    pending_resend_data = pending_resend_data[SEND_BATCH_SIZE:]

            time.sleep(0.01)
        except Exception as e:
            log(f"发送线程异常: {e}")

# ==================== 主流程 ====================
def main():
    global tcp_client, connected_to_monitor

    log("=" * 50)
    log("皮肤电手环采集程序启动（稳定发送版）")
    log("=" * 50)

    if not read_config():
        return

    if not update_file_path():
        return

    if not connect_serial_port(config_params['serial_port'], config_params['baudrate']):
        return

    if monitor_ip and student_seat_number:
        tcp_client = TCPSocketClient(monitor_ip, monitor_port, student_seat_number, config_params.get('student_id', ''))
        if tcp_client.connect():
            connected_to_monitor = True

    threading.Thread(target=collect_data, daemon=True).start()
    threading.Thread(target=data_sender_loop, daemon=True).start()

    while not stop_event.is_set():
        if tcp_client and tcp_client.connection_broken:
            log("检测到TCP断开，尝试重连")
            tcp_client.disconnect()
            tcp_client.connect()
        time.sleep(1)

if __name__ == "__main__":
    signal.signal(signal.SIGINT, lambda s, f: stop_event.set())
    signal.signal(signal.SIGTERM, lambda s, f: stop_event.set())
    main()