import threading
import queue
import time
import json
import socket
import select
import re
import signal
import webbrowser
from datetime import datetime
import configparser
import os
import sys
import shutil

if getattr(sys, 'frozen', False):
    base_dir = os.path.dirname(sys.executable)      # exe 同目录（可写）
    resource_dir = sys._MEIPASS                     # 打包资源（只读）
else:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    resource_dir = base_dir

user_config = os.path.join(base_dir, 'config.ini')
bundled_config = os.path.join(resource_dir, 'config.ini')

# 首次运行：把初始配置复制到 exe 同目录
if not os.path.exists(user_config) and os.path.exists(bundled_config):
    try:
        shutil.copy2(bundled_config, user_config)
        print(f"[INFO] 已生成配置文件: {user_config}")
    except Exception as e:
        print(f"[WARNING] 复制配置文件失败: {e}")

from typing import Dict, List, Optional, Any
from collections import deque
import traceback
from flask import Flask, request, jsonify, send_from_directory
from flask_socketio import SocketIO


# ==================== 配置文件管理 ====================
class ConfigManager:
    """配置管理器"""

    # 仅这些配置项会从外置 config.ini 读取或写入
    # 其余参数固定在 default_config 中，外置文件不再暴露
    EXTERNAL_CONFIG = {
        'Network': ['host', 'port'],
        'HTTP': ['host', 'port'],
    }

    def __init__(self, config_file=None):
        if config_file is None:
            config_file = user_config
        self.config_file = config_file
        self.config = configparser.ConfigParser()
        self.default_config = {
            'Network': {
                'host': '127.0.0.1',
                'port': '8889',
                'max_clients': '40',
                'timeout': '120'
            },
            'HTTP': {
                'host': '127.0.0.1',
                'port': '8899',
                'enabled': '1'
            },
            'Display': {
                'rows': '7',
                'columns': '6',
                'seats_per_page': '40',
                'update_interval': '100',
                'auto_scroll_log': '1',
                'max_log_lines': '1000'
            },
            'Seats': {
                'total_seats': '40'
            },
            'Web': {
                'auto_open_browser': '1',
                'async_mode': 'threading',
                'cors_allowed_origins': '*'
            }
        }

    def load(self):
        """加载配置文件"""
        if os.path.exists(self.config_file):
            self.config.read(self.config_file, encoding='utf-8')
            # 确保所有默认配置都存在
            for section, options in self.default_config.items():
                if not self.config.has_section(section):
                    self.config.add_section(section)
                for key, value in options.items():
                    if not self.config.has_option(section, key):
                        self.config.set(section, key, value)
        else:
            self.config.read_dict(self.default_config)
            self.save()
        return self.config

    def save(self):
        """保存配置文件（仅写入外置键，其余参数固定在代码默认值中）"""
        out = configparser.ConfigParser()
        for section, keys in self.EXTERNAL_CONFIG.items():
            out[section] = {
                key: self.get(section, key, self.default_config.get(section, {}).get(key, ''))
                for key in keys
            }
        with open(self.config_file, 'w', encoding='utf-8') as f:
            out.write(f)

    def get(self, section, key, default=None):
        """获取配置值"""
        try:
            return self.config.get(section, key)
        except:
            return default

    def getint(self, section, key, default=0):
        """获取整数配置值"""
        try:
            return self.config.getint(section, key)
        except:
            return default


# ==================== 日志管理器 ====================
class LogManager:
    """日志管理器 - 增强版本，支持文件日志记录"""

    def __init__(self, max_lines=1000, enable_file_log=True, log_dir="logs"):
        self.max_lines = max_lines
        self.log_queue = queue.Queue()
        self.log_list = []
        self.log_lock = threading.Lock()

        # 文件日志配置
        self.enable_file_log = enable_file_log
        self.log_dir = log_dir
        self.log_file_path = None
        self.file_lock = threading.Lock()

        # 初始化文件日志
        if self.enable_file_log:
            self._init_file_log()

    def _init_file_log(self):
        """初始化文件日志"""
        try:
            # 创建日志目录
            os.makedirs(self.log_dir, exist_ok=True)

            # 生成日志文件名（按日期）
            today = datetime.now().strftime("%Y-%m-%d")
            self.log_file_path = os.path.join(self.log_dir, f"monitor_{today}.log")

            # 写入文件头
            with open(self.log_file_path, 'a', encoding='utf-8') as f:
                f.write(f"\n{'='*60}\n")
                f.write(f"监控端启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"{'='*60}\n")

            print(f"[LOG] 文件日志已启用: {self.log_file_path}")
        except Exception as e:
            print(f"[ERROR] 初始化文件日志失败: {e}")
            self.enable_file_log = False

    def add_log(self, level, message, seat=None):
        """添加日志"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        seat_info = f"[座位{seat}] " if seat else ""
        log_entry = f"[{timestamp}] [{level}] {seat_info}{message}"

        with self.log_lock:
            self.log_list.append(log_entry)
            if len(self.log_list) > self.max_lines:
                self.log_list.pop(0)

        # 放入队列供GUI线程处理
        self.log_queue.put(log_entry)

        # 同时打印到控制台
        print(log_entry)

        # 写入文件日志
        if self.enable_file_log:
            self._write_to_file(log_entry)

    def _write_to_file(self, log_entry):
        """写入日志到文件"""
        if not self.enable_file_log or not self.log_file_path:
            return

        try:
            with self.file_lock:
                with open(self.log_file_path, 'a', encoding='utf-8') as f:
                    f.write(log_entry + "\n")
        except Exception as e:
            print(f"[ERROR] 写入日志文件失败: {e}")

    def get_logs(self, count=100):
        """获取最近的日志"""
        with self.log_lock:
            return self.log_list[-count:] if count > 0 else self.log_list.copy()

    def clear(self):
        """清空日志"""
        with self.log_lock:
            self.log_list.clear()
        # 清空队列
        while not self.log_queue.empty():
            try:
                self.log_queue.get_nowait()
            except queue.Empty:
                break

    def get_log_file_path(self):
        """获取日志文件路径"""
        return self.log_file_path


# ==================== TCP服务器类 ====================
class TCPServer:
    """TCP服务器，监听端口，接受多个客户端连接"""

    def __init__(self, host, port, log_manager, config_manager):
        self.host = host
        self.port = port
        self.log = log_manager
        self.config = config_manager
        self.running = False

        # 服务器套接字
        self.server_socket = None

        # 客户端管理 {socket: {address, seat, buffer, connected_time}}
        self.clients = {}
        self.clients_lock = threading.Lock()

        # 消息队列
        self.message_queue = queue.Queue()

        # 座位状态字典 {seat: {connected, socket, address, last_active, data}}
        self.seat_states = {}
        self.seat_states_lock = threading.Lock()

        # 消息去重字典，记录最近处理的消息 {seat: last_timestamp}
        self.last_message_timestamps = {}
        self.message_lock = threading.Lock()

        # 定期更新last_active时间的线程
        self.update_active_thread = None
        self.update_active_running = False
        # last_active 更新日志限频：{seat: 上次打印时间}
        self._last_active_log_time = {}

        # 初始化座位状态
        self.init_seat_states()

    def init_seat_states(self):
        """初始化所有座位状态"""
        total_seats = self.config.getint('Seats', 'total_seats', 30)

        with self.seat_states_lock:
            for i in range(1, total_seats + 1):
                seat = str(i)
                self.seat_states[seat] = {
                    'connected': False,
                    'socket': None,
                    'address': None,
                    'last_active': 0,
                    'data': deque(maxlen=60),  # 存储最近60条数据（1分钟，每秒一条）
                    'alerts': {}
                }

    def start(self):
        """启动TCP服务器"""
        try:
            self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server_socket.bind((self.host, self.port))
            self.server_socket.listen(10)  # 最多10个等待连接
            self.server_socket.setblocking(False)
            self.running = True

            # 启动定期更新last_active时间的线程
            self.update_active_running = True
            self.update_active_thread = threading.Thread(target=self._update_last_active, daemon=True)
            self.update_active_thread.start()

            self.log.add_log("INFO", f"TCP服务器启动在 {self.host}:{self.port}")
            return True
        except Exception as e:
            self.log.add_log("ERROR", f"启动TCP服务器失败: {e}")
            return False

    def stop(self):
        """停止TCP服务器"""
        self.running = False

        # 停止定期更新last_active时间的线程
        self.update_active_running = False
        if self.update_active_thread and self.update_active_thread.is_alive():
            self.update_active_thread.join(timeout=2)

        with self.clients_lock:
            for sock, client_info in list(self.clients.items()):
                try:
                    sock.close()
                except:
                    pass
            self.clients.clear()

        if self.server_socket:
            try:
                self.server_socket.close()
            except:
                pass
            self.server_socket = None

        self.log.add_log("INFO", "TCP服务器已停止")

    def run(self):
        """服务器主循环"""
        self.log.add_log("INFO", "TCP服务器线程启动")

        # 启动一个线程来处理消息队列
        #queue_thread = threading.Thread(target=self.process_message_queue, daemon=True)
        #queue_thread.start()

        while self.running:
            try:
                # 检查服务器套接字是否存在
                if not self.server_socket:
                    time.sleep(1)
                    continue

                # 准备select监听列表
                read_list = [self.server_socket]
                error_list = [self.server_socket]

                with self.clients_lock:
                    for sock in self.clients.keys():
                        read_list.append(sock)
                        error_list.append(sock)

                # 使用select监听
                readable, _, exceptional = select.select(read_list, [], error_list, 1.0)

                # 处理可读套接字
                for sock in readable:
                    if sock is self.server_socket:
                        # 有新连接
                        self.accept_client()
                    else:
                        # 有客户端数据
                        self.handle_client_data(sock)

                # 处理异常套接字
                for sock in exceptional:
                    if sock is not self.server_socket:
                        self.remove_client(sock, "连接异常")

                # 检查超时连接
                self.check_timeout_clients()

                # 短暂休眠
                time.sleep(0.01)

            except socket.error as e:
                self.log.add_log("ERROR", f"TCP服务器网络错误: {e}")
                time.sleep(1)
            except Exception as e:
                self.log.add_log("ERROR", f"TCP服务器循环错误: {e}")
                # 打印详细错误信息
                import traceback
                error_trace = traceback.format_exc()
                self.log.add_log("ERROR", f"错误详情: {error_trace}")
                time.sleep(1)

        self.log.add_log("INFO", "TCP服务器线程结束")

    def _update_last_active(self):
        """定期更新已连接座位的last_active时间"""
        self.log.add_log("INFO", "定期更新last_active时间的线程启动")
        
        while self.update_active_running:
            try:
                time.sleep(5)  # 每5秒更新一次
                
                current_time = time.time()
                with self.seat_states_lock:
                    for seat, state in self.seat_states.items():
                        # 只更新已连接且有连接断开警告的座位
                        if state['connected'] and 'connection' in state['alerts']:
                            state['last_active'] = current_time
                            # 日志限频：每个座位最多每分钟打印一次，避免刷屏
                            last_log = self._last_active_log_time.get(seat, 0)
                            if current_time - last_log >= 60:
                                self._last_active_log_time[seat] = current_time
                                self.log.add_log("DEBUG", f"更新座位{seat}的last_active时间", seat)
                            
            except Exception as e:
                self.log.add_log("ERROR", f"更新last_active时间时出错: {e}")
                time.sleep(1)
        
        self.log.add_log("INFO", "定期更新last_active时间的线程结束")

    def accept_client(self):
        """接受新客户端连接"""
        try:
            client_socket, address = self.server_socket.accept()
            client_socket.setblocking(False)

            client_info = {
                'address': address,
                'seat': None,
                'buffer': b'',
                'connected_time': time.time()
            }

            with self.clients_lock:
                self.clients[client_socket] = client_info

            self.log.add_log("INFO", f"新连接来自 {address[0]}:{address[1]}")

        except Exception as e:
            self.log.add_log("ERROR", f"接受客户端连接失败: {e}")

    def handle_client_data(self, sock):
        """处理客户端数据，按照JSON#格式解析"""
        try:
            data = sock.recv(4096)
            if not data:
                # 连接已关闭
                self.remove_client(sock, "连接关闭")
                return

            messages = []
            with self.clients_lock:
                client_info = self.clients.get(sock)
                if client_info is None:
                    return

                # 添加到缓冲区，并拆分出所有完整消息（以#分隔）
                client_info['buffer'] += data
                buffer = client_info['buffer']

                while b'#' in buffer:
                    pos = buffer.find(b'#')
                    messages.append(buffer[:pos])
                    buffer = buffer[pos + 1:]

                client_info['buffer'] = buffer

            # 在锁外处理消息，避免处理函数再次获取 clients_lock 导致死锁
            for message_data in messages:
                if message_data:
                    self.process_message(sock, client_info, message_data)

        except socket.error as e:
            self.log.add_log("ERROR", f"处理客户端数据错误: {e}")
            self.remove_client(sock, "连接错误")
        except Exception as e:
            self.log.add_log("ERROR", f"处理客户端数据异常: {e}")
            self.remove_client(sock, "处理异常")

    def process_message(self, sock, client_info, message_data):
        """处理单条JSON消息"""
        try:
            # 解码消息
            try:
                msg_str = message_data.decode('utf-8').strip()
            except UnicodeDecodeError:
                try:
                    msg_str = message_data.decode('gbk').strip()
                except:
                    self.log.add_log("WARNING", "无法解码消息，跳过")
                    return

            # 解析JSON
            try:
                message = json.loads(msg_str)
            except json.JSONDecodeError as e:
                self.log.add_log("ERROR", f"JSON解析失败: {e}")
                return

            # 处理消息类型
            msg_type = message.get('type', 'unknown')

            if msg_type == 'init':
                self.handle_init_message(sock, client_info, message)
            elif msg_type == 'data':
                self.handle_data_message(sock, client_info, message)
            elif msg_type == 'disconnect':
                self.handle_disconnect_message(sock, client_info, message)
            elif msg_type == 'connection_status':
                self.handle_connection_status_message(sock, client_info, message)
            elif msg_type == 'wear_status':
                self.handle_wear_status_message(sock, client_info, message)
            else:
                self.log.add_log("WARNING", f"未知消息类型: {msg_type}")

        except Exception as e:
            self.log.add_log("ERROR", f"处理消息失败: {e}")

    def handle_init_message(self, sock, client_info, message):
        """处理初始化消息"""
        seat = str(message.get('seat', '0'))
        device_type = message.get('device_type', 'unknown')
        address = client_info.get('address', ('unknown', 'unknown'))
        ip, port = address

        # 打印接收到的初始化消息详情
        self.log.add_log("DEBUG", f"接收到初始化消息: seat={seat}, device_type={device_type}, from={ip}:{port}", seat)

        # 验证座位号是否合法
        total_seats = self.config.getint('Seats', 'total_seats', 30)
        if not seat.isdigit() or not (1 <= int(seat) <= total_seats):
            self.log.add_log("WARNING", f"无效座位号: {seat} (范围: 1-{total_seats})", seat)
            self.send_response(sock, {
                "type": "error",
                "message": f"invalid seat (1-{total_seats})",
                "seat": seat
            })
            self.remove_client(sock, "无效座位号")
            return

        # 检查是否已有该座位连接
        with self.seat_states_lock:
            if self.seat_states[seat]['connected']:
                existing_address = self.seat_states[seat].get('address', ('unknown', 'unknown'))
                existing_ip, existing_port = existing_address
                self.log.add_log("WARNING", f"座位{seat}已被占用，来自: {existing_ip}:{existing_port}", seat)
                self.send_response(sock, {
                    "type": "error",
                    "message": "seat already connected",
                    "seat": seat
                })
                return

        # 更新客户端信息
        client_info['seat'] = seat
        self.log.add_log("DEBUG", f"为客户端 {ip}:{port} 分配座位: {seat}")

        # 新连接重置该座位的消息去重记录（客户端进程重启后消息ID会从1重新开始）
        with self.message_lock:
            self.last_message_timestamps.pop(f'{seat}_id', None)
            self.last_message_timestamps.pop(f'{seat}_time', None)

        # 发送连接成功响应（先发送响应，再更新状态）
        success = self.send_response(sock, {
            "type": "connected",
            "seat": seat,
            "message": "connection successful"
        })

        if success:
            # 更新座位状态
            with self.seat_states_lock:
                self.seat_states[seat].update({
                    "connected": True,
                    "socket": sock,
                    "address": client_info['address'],
                    "last_active": time.time(),
                    "data": deque(maxlen=60),  # 保持deque类型，存储最近60条数据
                    "alerts": {}
                })

            # 通知GUI更新
            self.message_queue.put({
                "type": "seat_connected",
                "seat": seat,
                "address": f"{ip}:{port}"
            })

            self.log.add_log("INFO", f"座位{seat}连接成功，来自: {ip}:{port}", seat)
        else:
            self.log.add_log("ERROR", f"发送连接响应失败，座位{seat}", seat)
            # 不更新座位状态，直接移除客户端
            self.remove_client(sock, "发送响应失败")

    def handle_data_message(self, sock, client_info, message):
        """处理数据消息"""
        seat = client_info.get('seat')
        if not seat:
            seat = message.get('seat')
            if not seat:
                return

        data = message.get('data', {})

        with self.seat_states_lock:
            if seat in self.seat_states:
                if isinstance(data, list):
                    for data_point in data:
                        self.seat_states[seat]['data'].append({
                            'timestamp': data_point.get('timestamp', time.time()),
                            'data': data_point
                        })
                else:
                    self.seat_states[seat]['data'].append({
                        'timestamp': time.time(),
                        'data': data
                    })
                self.seat_states[seat]['last_active'] = time.time()

                # 通知前端推送座位快照，否则网页不会自动刷新
                self.message_queue.put({
                    'type': 'seat_data',
                    'seat': seat
                })

    def handle_disconnect_message(self, sock, client_info, message):
        """处理断开连接消息"""
        seat = client_info.get('seat')
        if not seat:
            seat = message.get('seat', 'unknown')
        
        self.log.add_log("INFO", f"收到座位{seat}的断开连接请求")
        self.remove_client(sock, "客户端主动断开连接")

    def handle_connection_status_message(self, sock, client_info, message):
        """处理连接状态变更消息"""
        seat = message.get('seat')
        status = message.get('status')
        timestamp = message.get('timestamp', time.time())
        device_type = message.get('device_type', 'unknown')
        message_id = message.get('message_id', 0)

        if not seat:
            self.log.add_log("WARNING", "连接状态消息缺少座位号")
            return

        if status not in ['disconnected', 'reconnected']:
            self.log.add_log("WARNING", f"未知的连接状态: {status}")
            return

        # 消息去重检查（基于消息ID和时间戳）
        with self.message_lock:
            # 检查消息ID
            if message_id > 0:
                last_message_id = self.last_message_timestamps.get(f'{seat}_id', 0)
                if message_id <= last_message_id:
                    self.log.add_log("DEBUG", f"忽略重复的连接状态消息(基于ID): seat={seat}, status={status}, msg_id={message_id}")
                    return
                # 更新最后处理的消息ID
                self.last_message_timestamps[f'{seat}_id'] = message_id

            # 检查时间戳（防止消息ID重复但时间戳不同的情况）
            last_timestamp = self.last_message_timestamps.get(f'{seat}_time', 0)
            # 如果消息时间戳小于等于上次处理的时间戳，可能是重复消息
            if timestamp <= last_timestamp + 0.1:  # 允许0.1秒的误差
                self.log.add_log("DEBUG", f"忽略重复的连接状态消息(基于时间): seat={seat}, status={status}, timestamp={timestamp}")
                return
            # 更新最后处理的时间戳
            self.last_message_timestamps[f'{seat}_time'] = timestamp

        # 更新座位状态
        with self.seat_states_lock:
            if seat in self.seat_states:
                if status == 'disconnected':
                    # 标记为警告状态
                    self.seat_states[seat]['alerts']['connection'] = {
                        'time': timestamp,
                        'message': '设备连接断开',
                        'message_id': message_id
                    }
                    self.log.add_log("WARNING", f"座位{seat}设备连接断开, 消息ID={message_id}", seat)
                elif status == 'reconnected':
                    # 移除警告状态
                    if 'connection' in self.seat_states[seat]['alerts']:
                        del self.seat_states[seat]['alerts']['connection']
                        self.log.add_log("INFO", f"座位{seat}设备已重新连接, 消息ID={message_id}, 连接警告已清除", seat)
                    else:
                        self.log.add_log("INFO", f"座位{seat}设备重新连接, 消息ID={message_id}", seat)

                # 更新最后活跃时间
                self.seat_states[seat]['last_active'] = timestamp

        # 通知GUI更新
        self.message_queue.put({
            'type': 'seat_alert' if status == 'disconnected' else 'seat_data',
            'seat': seat,
            'alert_type': 'connection' if status == 'disconnected' else None,
            'message': '设备连接断开' if status == 'disconnected' else '设备重新连接',
            'timestamp': timestamp,
            'message_id': message_id
        })

        self.log.add_log("INFO", f"处理连接状态消息: seat={seat}, status={status}, timestamp={timestamp}, message_id={message_id}")

        # 发送确认响应给客户端
        if sock:
            self.send_response(sock, {
                'type': 'ack',
                'message_type': 'connection_status',
                'seat': seat,
                'status': status,
                'message_id': message_id,
                'timestamp': timestamp,
                'message': '确认收到连接状态消息'
            })

    def handle_wear_status_message(self, sock, client_info, message):
        """处理设备佩戴状态消息（佩戴异常/佩戴正常）"""
        seat = message.get('seat')
        status = message.get('status')
        timestamp = message.get('timestamp', time.time())

        if not seat:
            self.log.add_log("WARNING", "佩戴状态消息缺少座位号")
            return

        if status not in ['abnormal', 'normal']:
            self.log.add_log("WARNING", f"未知的佩戴状态: {status}")
            return

        # 更新座位状态
        with self.seat_states_lock:
            if seat in self.seat_states:
                if status == 'abnormal':
                    # 标记为佩戴异常
                    self.seat_states[seat]['alerts']['wear'] = {
                        'time': timestamp,
                        'message': '设备佩戴异常'
                    }
                    self.log.add_log("WARNING", f"座位{seat}设备佩戴异常", seat)
                elif status == 'normal':
                    # 移除佩戴异常状态
                    if 'wear' in self.seat_states[seat]['alerts']:
                        del self.seat_states[seat]['alerts']['wear']
                        self.log.add_log("INFO", f"座位{seat}设备佩戴恢复正常", seat)
                    else:
                        self.log.add_log("INFO", f"座位{seat}设备佩戴正常", seat)

                # 更新最后活跃时间
                self.seat_states[seat]['last_active'] = timestamp

        # 通知前端更新
        self.message_queue.put({
            'type': 'seat_alert' if status == 'abnormal' else 'seat_data',
            'seat': seat,
            'alert_type': 'wear' if status == 'abnormal' else None,
            'message': '设备佩戴异常' if status == 'abnormal' else '设备佩戴正常',
            'timestamp': timestamp
        })

        self.log.add_log("INFO", f"处理佩戴状态消息: seat={seat}, status={status}, timestamp={timestamp}")

    def get_status_color(self, state):
        """获取座位状态颜色代码 - 基于连接状态和佩戴状态"""
        if not state['connected']:
            return "灰色"  # 未连接
        elif state['alerts']:
            return "红色"  # 报警状态（设备连接断开或佩戴异常）
        else:
            return "绿色"  # 正常连接

    def get_status_text(self, state):
        """获取座位状态文本描述 - 基于连接状态和佩戴状态"""
        if not state['connected']:
            return "未连接"
        elif state['alerts']:
            alerts = state['alerts']
            if 'wear' in alerts:
                return "设备佩戴异常"
            elif 'connection' in alerts:
                return "连接断开"
            return "已连接 (报警)"
        else:
            return "佩戴正常"

    def check_alerts(self, seat, data):
        """检查报警条件"""
        alerts = {}

        # 更新报警状态
        with self.seat_states_lock:
            if alerts:
                self.seat_states[seat]['alerts'].update(alerts)

                # 通知GUI有报警
                for alert_type, alert_info in alerts.items():
                    self.message_queue.put({
                        'type': 'seat_alert',
                        'seat': seat,
                        'alert_type': alert_type,
                        'value': alert_info['value'],
                        'message': alert_info['message']
                    })

    '''
        def send_response(self, sock, response):
        """发送响应给客户端"""
        try:
            # 确保只发送单条JSON消息，以#结尾
            response_str = json.dumps(response) + '#'
            sock.send(response_str.encode('utf-8'))
            self.log.add_log("DEBUG", f"发送响应: {response_str}", response.get('seat'))
        except Exception as e:
            self.log.add_log("ERROR", f"发送响应失败: {e}")
    '''


    def send_response(self, sock, response):
        """发送响应给客户端"""
        try:
            # 检查socket是否仍然有效
            if sock.fileno() == -1:
                self.log.add_log("WARNING", "Socket已关闭，无法发送响应", response.get('seat'))
                return False

            # 确保只发送单条JSON消息，以#结尾
            response_str = json.dumps(response, ensure_ascii=False) + '#'
            sock.send(response_str.encode('utf-8'))
            self.log.add_log("DEBUG", f"发送响应: {response_str}", response.get('seat'))
            return True
        except socket.error as e:
            self.log.add_log("ERROR", f"发送响应失败 (socket错误): {e}", response.get('seat'))
            # 移除无效的客户端
            self.remove_client(sock, "发送响应时socket错误")
            return False
        except Exception as e:
            self.log.add_log("ERROR", f"发送响应失败: {e}", response.get('seat'))
            return False

    def remove_client(self, sock, reason=""):
        """移除客户端"""
        seat = None

        try:
            with self.clients_lock:
                if sock in self.clients:
                    client_info = self.clients[sock]
                    seat = client_info.get('seat')

                    try:
                        sock.close()
                    except Exception as e:
                        self.log.add_log("WARNING", f"关闭socket失败: {e}")

                    self.clients.pop(sock, None)

            if seat:
                # 更新座位状态
                with self.seat_states_lock:
                    if seat in self.seat_states:
                        self.seat_states[seat].update({
                            'connected': False,
                            'socket': None,
                            'address': None,
                            'last_active': 0
                        })

                # 通知GUI
                self.message_queue.put({
                    'type': 'seat_disconnected',
                    'seat': seat,
                    'reason': reason
                })

                self.log.add_log("INFO", f"座位{seat}断开连接: {reason}", seat)
        except Exception as e:
            self.log.add_log("ERROR", f"移除客户端失败: {e}")

    def check_timeout_clients(self):
        """检查超时客户端"""
        try:
            current_time = time.time()
            timeout = self.config.getint('Network', 'timeout', 120)

            clients_to_remove = []
            with self.clients_lock:
                for sock, client_info in list(self.clients.items()):
                    seat = client_info.get('seat')
                    if seat:
                        with self.seat_states_lock:
                            if seat in self.seat_states:
                                last_active = self.seat_states[seat]['last_active']
                                if current_time - last_active > timeout:
                                    clients_to_remove.append((sock, seat))

            # 必须在释放 clients_lock 后再移除，否则会重复获取同一把非重入锁导致死锁
            for sock, seat in clients_to_remove:
                self.remove_client(sock, "连接超时")
        except Exception as e:
            self.log.add_log("ERROR", f"检查超时客户端失败: {e}")
    '''
    def get_seat_states(self):
        """获取座位状态副本"""
        import copy
        with self.seat_states_lock:
            return {seat: copy.deepcopy(state) for seat, state in self.seat_states.items()}
    '''


    def get_seat_states(self):
        seat_states_copy = {}
        with self.seat_states_lock:
            for seat, state in self.seat_states.items():
                # 创建不包含socket的副本
                state_copy = {
                    'connected': state['connected'],
                    'socket': None,  # 不复制socket对象
                    'address': state['address'],
                    'last_active': state['last_active'],
                    'data': list(state['data']),  # 将deque转换为列表
                    'alerts': state['alerts'].copy()  # 浅拷贝报警字典
                }
                seat_states_copy[seat] = state_copy

        return seat_states_copy

    def get_connected_seats(self):
        """获取已连接的座位列表"""
        connected_seats = []
        with self.seat_states_lock:
            for seat, state in self.seat_states.items():
                if state['connected']:
                    connected_seats.append(seat)
        return connected_seats

class HTTPServer:
    """基于Flask-SocketIO的HTTP/WS服务器，用于接收Dify平台请求并实时推送监控数据到浏览器"""

    def __init__(self, host, port, log_manager, tcp_server, config_manager):
        self.host = host
        self.port = port
        self.log = log_manager
        self.tcp_server = tcp_server
        self.config = config_manager
        self.running = False

        # Flask 应用（静态目录指向项目根 static/）
        if getattr(sys, 'frozen', False):
            static_dir = os.path.join(sys._MEIPASS, 'static')
        else:
            static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
        self.app = Flask(__name__, static_folder=static_dir, static_url_path='/static')

        # SocketIO（threading 模式，零额外依赖）
        async_mode = 'threading'
        try:
            cors = self.config.get('Web', 'cors_allowed_origins', fallback='*') or '*'
        except Exception:
            cors = '*'
        self.socketio = SocketIO(self.app, async_mode=async_mode, cors_allowed_origins=cors)

        self.thread = None              # socketio.run 的 daemon 线程
        self.pump_thread = None         # 队列泵线程
        self.pump_stop_event = threading.Event()
        self._last_server_running = None
        self._last_stats_emit = 0.0
        self._selected_seat = None      # 记录前端选中的座位（仅显示用）

        self._setup_routes()
        self._setup_socketio_handlers()

    # ==============================
    # Flask 路由定义
    # ==============================
    def _setup_routes(self):

        @self.app.route('/')
        def index():
            """主页：返回 static/index.html"""
            return send_from_directory(self.app.static_folder, 'index.html')

        @self.app.route('/api/eeg/data', methods=['GET', 'POST'])
        def get_eeg_data():
            seat = request.args.get('seat')

            if not seat:
                return jsonify({"error": "必须提供seat参数"}), 400

            eeg_data = self.get_seat_eeg_data(seat)

            if not eeg_data:
                return jsonify({"error": "无数据或未连接"}), 404

            return jsonify(eeg_data)

        @self.app.route('/api/eeg/all', methods=['GET', 'POST'])
        def get_all_eeg_data():
            """获取所有座位的EEG数据

            查询参数:
                connected_only: 可选，值为 1/true 时只返回已连接且有数据的座位
            """
            connected_only = request.args.get('connected_only', '0').lower() in ('1', 'true', 'yes')

            all_data = self.get_all_seats_eeg_data(connected_only=connected_only)

            return jsonify({
                "success": True,
                "total_seats": all_data['total_seats'],
                "connected_seats": all_data['connected_seats'],
                "returned_seats": len(all_data['seats']),
                "seats": all_data['seats']
            })


        @self.app.route('/api/health', methods=['GET'])
        def health():
            return jsonify(self.get_server_status())

    # ==============================
    # Socket.IO 事件处理
    # ==============================
    def _setup_socketio_handlers(self):

        @self.socketio.on('connect')
        def on_connect():
            """客户端连入时推送初始全量状态"""
            payload = self._build_initial_state()
            self.socketio.emit('initial_state', payload)

        @self.socketio.on('start_server')
        def on_start_server():
            """启动 TCP 后端"""
            if self.tcp_server.running:
                self.log.add_log("WARNING", "TCP服务器已在运行，忽略启动请求")
                self.socketio.emit('server_status', {"running": True})
                return
            if self.tcp_server.start():
                run_thread = threading.Thread(target=self.tcp_server.run, daemon=True)
                run_thread.start()
                self.log.add_log("INFO", "通过Web端启动TCP服务器")
            # 不管成功失败都广播最新状态
            self.socketio.emit('server_status', {"running": self.tcp_server.running})

        @self.socketio.on('stop_server')
        def on_stop_server(data=None):
            """停止 TCP 后端"""
            if not self.tcp_server.running:
                self.log.add_log("WARNING", "TCP服务器未在运行，忽略停止请求")
                self.socketio.emit('server_status', {"running": False})
                return
            self.tcp_server.stop()
            self.log.add_log("INFO", "通过Web端停止TCP服务器")
            self.socketio.emit('server_status', {"running": False})

        @self.socketio.on('select_seat')
        def on_select_seat(data):
            """记录前端选中的座位"""
            if isinstance(data, dict):
                self._selected_seat = str(data.get('seat', ''))

    def _build_initial_state(self):
        """构造初始全量状态 payload"""
        seat_states = self.tcp_server.get_seat_states()
        seats = []
        for seat, state in seat_states.items():
            seats.append({
                'seat': seat,
                'connected': state.get('connected', False),
                'alerts': state.get('alerts', {}),
                'address': self._addr_to_str(state.get('address')),
                'last_active': state.get('last_active', 0)
            })

        connected = len(self.tcp_server.get_connected_seats()) if self.tcp_server else 0
        total_seats = self.config.getint('Seats', 'total_seats', 30)

        return {
            'seats': seats,
            'logs': self.log.get_logs(count=200),
            'stats': {'connected': connected, 'total': total_seats},
            'server_status': {'running': bool(self.tcp_server and self.tcp_server.running)},
            'config': {
                'rows': self.config.getint('Display', 'rows', 5),
                'columns': self.config.getint('Display', 'columns', 6),
                'seats_per_page': self.config.getint('Display', 'seats_per_page', 35),
                'total_seats': total_seats,
                'max_log_lines': self.config.getint('Display', 'max_log_lines', 1000)
            }
        }

    @staticmethod
    def _addr_to_str(addr):
        """把 (ip, port) 转成 'ip:port' 字符串，便于 JSON 序列化"""
        if not addr:
            return None
        if isinstance(addr, (list, tuple)) and len(addr) >= 2:
            return f"{addr[0]}:{addr[1]}"
        return str(addr)

    def _seat_snapshot(self, seat):
        """取单座位快照（不含 socket）"""
        seat_states = self.tcp_server.get_seat_states()
        if seat not in seat_states:
            return None
        state = seat_states[seat]
        return {
            'seat': seat,
            'connected': state.get('connected', False),
            'alerts': state.get('alerts', {}),
            'address': self._addr_to_str(state.get('address')),
            'last_active': state.get('last_active', 0)
        }

    def _pump_queues(self):
        """队列泵线程：消费 TCP 消息队列与日志队列，广播到浏览器"""
        log_level_re = re.compile(r'\[(ERROR|WARNING|INFO|DEBUG|ALERT)\]')
        while not self.pump_stop_event.is_set():
            # 1) 处理 TCP 消息队列（非阻塞批量）
            processed = 0
            while processed < 50 and not self.pump_stop_event.is_set():
                try:
                    message = self.tcp_server.message_queue.get(timeout=0.05)
                except queue.Empty:
                    break
                processed += 1
                seat = str(message.get('seat', '')) if message.get('seat') else ''
                msg_type = message.get('type')
                # 座位状态变化都推送座位快照
                if seat and msg_type in ('seat_connected', 'seat_disconnected', 'seat_data', 'seat_alert'):
                    snap = self._seat_snapshot(seat)
                    if snap:
                        self.socketio.emit('seat_update', snap)
                # 连接断开立即同步连接统计
                if msg_type in ('seat_connected', 'seat_disconnected'):
                    self._emit_stats_now()

            # 2) 处理日志队列（非阻塞批量）
            logs_done = 0
            while logs_done < 20 and not self.pump_stop_event.is_set():
                try:
                    line = self.log.log_queue.get(timeout=0.02)
                except queue.Empty:
                    break
                logs_done += 1
                m = log_level_re.search(line)
                level = m.group(1) if m else 'INFO'
                self.socketio.emit('log', {'line': line, 'level': level})

            # 3) 每秒推送一次 connection_stats + server_status 检测
            now = time.time()
            if now - self._last_stats_emit >= 1.0:
                self._last_stats_emit = now
                self._emit_stats_now()
                # 检测 server 状态翻转
                cur_running = bool(self.tcp_server and self.tcp_server.running)
                if cur_running != self._last_server_running:
                    self._last_server_running = cur_running
                    self.socketio.emit('server_status', {'running': cur_running})

            # 短暂退避，避免空转
            if processed == 0 and logs_done == 0:
                time.sleep(0.05)

    def _emit_stats_now(self):
        """立即推送 connection_stats"""
        connected = len(self.tcp_server.get_connected_seats()) if self.tcp_server else 0
        total = self.config.getint('Seats', 'total_seats', 30)
        self.socketio.emit('connection_stats',
                           {'connected': connected, 'total': total})

    # ==============================
    # 启动 / 停止
    # ==============================
    def start(self):
        try:
            # 启动队列泵线程
            self.pump_stop_event.clear()
            self.pump_thread = threading.Thread(target=self._pump_queues, daemon=True)
            self.pump_thread.start()

            # socketio.run 是阻塞调用，跑在 daemon 线程
            self.thread = threading.Thread(target=self._run_socketio, daemon=True)
            self.thread.start()

            self.running = True
            self._last_server_running = bool(self.tcp_server and self.tcp_server.running)
            self.log.add_log("INFO",
                             f"Flask-SocketIO 服务器启动在 {self.host}:{self.port}")
            return True

        except Exception as e:
            self.log.add_log("ERROR", f"启动Flask-SocketIO服务器失败: {e}")
            return False

    def _run_socketio(self):
        """运行 socketio.run，allow_unsafe_werkzeug 用于新版 werkzeug"""
        try:
            self.socketio.run(
                self.app,
                host=self.host,
                port=self.port,
                allow_unsafe_werkzeug=True,
                use_reloader=False
            )
        except Exception as e:
            self.log.add_log("ERROR", f"socketio.run 异常: {e}")

    def stop(self):
        # 停止队列泵线程
        self.pump_stop_event.set()
        if self.pump_thread and self.pump_thread.is_alive():
            self.pump_thread.join(timeout=2)

        # 停止 socketio（threading 模式下通过结束 werkzeug server）
        try:
            self.socketio.stop()
        except Exception:
            pass

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)

        self.running = False
        self.log.add_log("INFO", "Flask-SocketIO 服务器已停止")

    # ==============================
    # 业务方法（保持原逻辑）
    # ==============================
    def get_seat_eeg_data(self, seat):
        if not self.tcp_server:
            return None

        seat_states = self.tcp_server.get_seat_states()

        if seat in seat_states:
            state = seat_states[seat]
            data_list = list(state.get('data', []))
            return {
                'connected': state.get('connected', False),
                'data': data_list,  # 返回最近的60条数据列表（1分钟，每秒一条）
                'count': len(data_list),
                'last_active': state.get('last_active', 0),
                'alerts': dict(state.get('alerts', {})),
                'address': self._addr_to_str(state.get('address'))
            }

        return None

    def get_all_seats_eeg_data(self, connected_only=False):
        """获取所有座位的EEG数据汇总

        参数:
            connected_only: 为True时只返回已连接且有数据的座位

        返回:
            dict: {
                'total_seats': 总座位数,
                'connected_seats': 已连接座位数,
                'seats': {seat: {connected, data, count, last_active}}
            }
        """
        if not self.tcp_server:
            return {'total_seats': 0, 'connected_seats': 0, 'seats': {}}

        seat_states = self.tcp_server.get_seat_states()
        seats_data = {}
        connected_count = 0

        for seat, state in seat_states.items():
            is_connected = state.get('connected', False)
            if is_connected:
                connected_count += 1

            # connected_only 模式下过滤掉未连接的座位
            if connected_only and not is_connected:
                continue

            data_list = list(state.get('data', []))
            seats_data[seat] = {
                'connected': is_connected,
                'data': data_list,  # 最近的60条数据
                'count': len(data_list),
                'last_active': state.get('last_active', 0)
            }

        return {
            'total_seats': len(seat_states),
            'connected_seats': connected_count,
            'seats': seats_data
        }

    def get_server_status(self):
        tcp_connected = len(self.tcp_server.get_connected_seats()) if self.tcp_server else 0

        return {
            "status": "healthy",
            "http_server": {
                "host": self.host,
                "port": self.port,
                "running": self.running
            },
            "tcp_server": {
                "connected_clients": tcp_connected
            }
        }


# ==================== Web监控入口类 ====================
class WebMonitor:
    """Web 监控端入口：替代原 EEGMonitorGUI 桌面版

    - 启动 HTTP/WS 服务器（含队列泵线程）
    - 自动打开浏览器到主页
    - 主线程阻塞在 socketio.run 内部（由 HTTPServer.thread 承载）
    - Ctrl+C 时调用 stop() 优雅退出
    """

    def __init__(self):
        # 初始化配置
        self.config_manager = ConfigManager()
        self.config = self.config_manager.load()

        # 初始化日志
        self.log_manager = LogManager(
            max_lines=self.config_manager.getint('Display', 'max_log_lines', 1000)
        )

        # TCP 服务器
        host = self.config_manager.get('Network', 'host', '127.0.0.1')
        port = self.config_manager.getint('Network', 'port', 8889)
        self.tcp_server = TCPServer(host, port, self.log_manager, self.config_manager)

        # HTTP/WS 服务器（新增 config_manager 参数供 SocketIO 读取 [Web] 配置）
        http_host = self.config_manager.get('HTTP', 'host', '0.0.0.0')
        http_port = self.config_manager.getint('HTTP', 'port', 8899)
        self.http_server = HTTPServer(
            http_host, http_port, self.log_manager,
            self.tcp_server, self.config_manager
        )

        self.running = False
        self._stop_done = False

    def start(self):
        """启动 Web 监控端"""
        if self.running:
            return
        self.running = True

        print("=== 脑电数据监控系统（Web 版）===")
        print(f"启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

        # 1) 启动 TCP 后端（监听 EEG 客户端连接）
        if not self.tcp_server.start():
            self.log_manager.add_log("ERROR", "TCP服务器启动失败")
        else:
            self.tcp_thread = threading.Thread(target=self.tcp_server.run, daemon=True)
            self.tcp_thread.start()
            self.log_manager.add_log("INFO", "TCP服务器线程已启动")

        # 2) 启动 HTTP/WS 服务器（内部启动 socketio.run + 队列泵线程）
        if not self.http_server.start():
            self.log_manager.add_log("ERROR", "HTTP/WS 服务器启动失败，程序退出")
            return

        # 3) 自动打开浏览器
        #    浏览器 URL 不再写死，自动检测本机当前局域网 IP，随网络环境变化
        if self.config_manager.getint('Web', 'auto_open_browser', 1):
            browser_host = self._get_browser_host()
            url = f"http://{browser_host}:{self.http_server.port}/"
            try:
                webbrowser.open(url)
                self.log_manager.add_log("INFO", f"已打开浏览器: {url}（本机IP: {browser_host}）")
            except Exception as e:
                self.log_manager.add_log("WARNING", f"打开浏览器失败: {e}，请手动访问 {url}")

        # 4) 注册 Ctrl+C 处理
        try:
            signal.signal(signal.SIGINT, self._signal_handler)
        except Exception:
            # 某些环境（如非主线程）无法注册信号，忽略
            pass

        # 5) 主线程阻塞：让 socketio.run daemon 线程持续运行
        try:
            while self.running:
                time.sleep(1.0)
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            self.stop()

    def _signal_handler(self, signum, frame):
        """Ctrl+C 信号处理"""
        self.log_manager.add_log("INFO", f"收到信号 {signum}，准备退出")
        self.running = False

    @staticmethod
    def _detect_lan_ip():
        """检测本机当前局域网 IP

        通过创建 UDP socket 并 connect 到公共 DNS（不真正发包，仅让系统选路由）
        来获取本机出口 IP。依次尝试多个目标，适配离线/受限网络环境。

        返回: IP 字符串；检测失败返回 None
        """
        targets = [('8.8.8.8', 53), ('223.5.5.5', 53), ('114.114.114.114', 53)]
        for target in targets:
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                # 设置短超时，避免某次尝试卡太久
                s.settimeout(0.5)
                s.connect(target)
                ip = s.getsockname()[0]
                if ip and not ip.startswith('127.') and not ip.startswith('169.254.'):
                    return ip
            except Exception:
                continue
            finally:
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass
        return None

    def _get_browser_host(self):
        """获取浏览器要打开的 host

        优先级：
          1) 自动检测本机当前局域网 IP（随网络变化）
          2) config.ini 中的 [HTTP].host
          3) 若配置为 0.0.0.0 / :: 等通配地址，回退到 127.0.0.1
        """
        lan_ip = self._detect_lan_ip()
        if lan_ip:
            return lan_ip
        cfg_host = (self.http_server.host or '').strip()
        if not cfg_host or cfg_host in ('0.0.0.0', '::', '::0'):
            return '127.0.0.1'
        return cfg_host

    def stop(self):
        """停止所有服务"""
        if self._stop_done:
            return
        self._stop_done = True
        self.running = False
        try:
            self.http_server.stop()
        except Exception as e:
            print(f"停止 HTTP/WS 服务器失败: {e}")
        try:
            self.tcp_server.stop()
        except Exception as e:
            print(f"停止 TCP 服务器失败: {e}")
        self.log_manager.add_log("INFO", "Web 监控端已停止")


# ==================== 主程序 ====================
def main():
    """主函数"""
    try:
        monitor = WebMonitor()
        monitor.start()
    except Exception as e:
        print(f"程序启动失败: {e}")
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()