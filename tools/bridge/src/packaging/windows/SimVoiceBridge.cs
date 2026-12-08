// SimVoice 辅助工具（原 SimVoice Bridge）for Windows：托盘程序，Windows 上唯一需要装的 SimVoice 程序。
// 功能：桥接上网（可开关）、给 8000 配 Wi‑Fi（原配网程序并入）、串口日志、线路测速、短信和通话记录、
// 从服务器同步板子脚本和烧录包（原 PowerShell 同步终端并入）。
// 运行时让 USB 连接的板子（Air780 / Air8000W）可以用这台电脑的网络，运行时让 USB 连接的板子（Air780 / Air8000W）可以用这台电脑的网络，
// 退出时板子改走别的线路（Wi‑Fi / 4G，按板子上的上网方式设置）。有 Wi‑Fi 的板子还能在这里配 Wi‑Fi。
// 和 macOS 版、simvoice_bridge.py 是同一套协议。串口帧：A5 5A + 2 字节长度 + IP 包；A5 5C + 2 字节长度 + JSON 控制消息。
// 只用 .NET Framework 自带的库，用系统的 csc 就能编译，语法限制在 C# 5。
using System;
using System.Web.Script.Serialization;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.IO.Ports;
using System.Linq;
using System.Management;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("SimVoice 辅助工具")]
[assembly: AssemblyProduct("SimVoice 辅助工具")]
[assembly: AssemblyCompany("SimVoice")]
[assembly: AssemblyVersion("1.9.0.0")]
[assembly: AssemblyFileVersion("1.9.0.0")]

namespace SimVoiceBridge
{
    // 给用户看的程序名。内部名字（记录文件夹、单实例锁、设置项）保持 SimVoiceBridge 不变：
    // 已有的记录照样能看到，新旧两版也不会同时运行。
    static class AppName
    {
        public static string Display
        {
            get { return CultureInfo.CurrentUICulture.Name.StartsWith("zh") ? "SimVoice 辅助工具" : "SimVoice Helper"; }
        }
    }

    enum Problem { NoPort, NoAnswer, PortBusy, DownloadMode, SelectedUnavailable, SelectedNoAnswer }

    class SerialDevice
    {
        public string Port;
        public string Name;
        public string Vendor;
        public bool IsKnownBoard { get { return Vendor == "19D1"; } }     // 合宙（AirM2M）
        public bool IsDownloadMode { get { return Vendor == "17D1"; } }   // 合宙模组的下载模式
    }

    static class Devices
    {
        /// 列出所有串口。USB 信息来自系统设备管理器，查不到时也保留端口，只是没有名称。
        public static List<SerialDevice> List()
        {
            var found = new Dictionary<string, SerialDevice>(StringComparer.OrdinalIgnoreCase);
            try
            {
                using (var searcher = new ManagementObjectSearcher("SELECT Name, DeviceID FROM Win32_PnPEntity WHERE Name LIKE '%(COM%)'"))
                using (var results = searcher.Get())
                {
                    foreach (ManagementBaseObject item in results)
                    {
                        string name = (item["Name"] as string) ?? "";
                        string id = (item["DeviceID"] as string) ?? "";
                        int open = name.LastIndexOf("(COM", StringComparison.OrdinalIgnoreCase);
                        int close = name.LastIndexOf(')');
                        if (open < 0 || close <= open) continue;
                        string port = name.Substring(open + 1, close - open - 1);
                        string vendor = "";
                        int at = id.IndexOf("VID_", StringComparison.OrdinalIgnoreCase);
                        if (at >= 0 && at + 8 <= id.Length) vendor = id.Substring(at + 4, 4).ToUpperInvariant();
                        found[port] = new SerialDevice { Port = port, Name = name.Substring(0, open).Trim(), Vendor = vendor };
                    }
                }
            }
            catch (Exception) { }
            foreach (string port in SerialPort.GetPortNames())
            {
                if (!found.ContainsKey(port)) found[port] = new SerialDevice { Port = port, Name = "", Vendor = "" };
            }
            // 已知的板子排最前；同一块板的多个口从大到小试。不是 USB 的串口（比如主板 COM1）排最后。
            return found.Values
                .OrderByDescending(d => d.IsKnownBoard)
                .ThenByDescending(d => d.Vendor != "")
                .ThenByDescending(d => PortNumber(d.Port))
                .ToList();
        }

        static int PortNumber(string port)
        {
            int value;
            return int.TryParse(port.Replace("COM", ""), out value) ? value : 0;
        }
    }

    // 串口的抽象：正式运行用真串口，自动测试用 TCP 代替。
    interface ILink : IDisposable
    {
        byte[] ReadAvailable();   // 没数据返回空数组，断开时抛异常
        void Write(byte[] data);
        void Flush();
    }

    class SerialLink : ILink
    {
        readonly SerialPort port;
        readonly byte[] buffer = new byte[65536];

        public SerialLink(string name)
        {
            port = new SerialPort(name, 115200, Parity.None, 8, StopBits.One);
            port.DtrEnable = true;   // USB 虚拟串口要有 DTR，板子才会发数据
            port.RtsEnable = true;
            port.ReadTimeout = 100;
            port.WriteTimeout = 2000;
            port.ReadBufferSize = 1048576;
            port.WriteBufferSize = 1048576;
            port.Open();
        }

        public byte[] ReadAvailable()
        {
            int available = port.BytesToRead;
            if (available <= 0) return new byte[0];
            int count = port.Read(buffer, 0, Math.Min(available, buffer.Length));
            var data = new byte[count];
            Array.Copy(buffer, data, count);
            return data;
        }

        public void Write(byte[] data) { port.Write(data, 0, data.Length); }

        public void Flush()
        {
            var deadline = DateTime.UtcNow.AddMilliseconds(500);
            while (port.BytesToWrite > 0 && DateTime.UtcNow < deadline) Thread.Sleep(10);
        }

        public void Dispose()
        {
            // USB 被拔掉时 Close 可能卡住，放到后台关，不挡住主流程。
            var closing = new Thread(() => { try { port.Close(); } catch (Exception) { } });
            closing.IsBackground = true;
            closing.Start();
            closing.Join(1000);
        }
    }

    class TcpLink : ILink
    {
        readonly Socket socket;
        readonly byte[] buffer = new byte[65536];

        public TcpLink(string target)
        {
            string[] parts = target.Split(new[] { ':' });
            socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
            socket.NoDelay = true;
            socket.Connect(IPAddress.Parse(parts[0]), int.Parse(parts[1]));
        }

        public byte[] ReadAvailable()
        {
            if (!socket.Poll(0, SelectMode.SelectRead)) return new byte[0];
            int count = socket.Receive(buffer);
            if (count == 0) throw new IOException("closed");
            var data = new byte[count];
            Array.Copy(buffer, data, count);
            return data;
        }

        public void Write(byte[] data) { socket.Send(data); }
        public void Flush() { Thread.Sleep(100); }
        public void Dispose() { socket.Close(); }
    }

    static class Packets
    {
        public static readonly byte[] BoardIP = { 10, 77, 0, 2 };
        public static readonly byte[] BridgeIP = { 10, 77, 0, 1 };
        public const byte FIN = 1, SYN = 2, RST = 4, PSH = 8, ACK = 16;

        public static ushort Checksum(byte[] data, int length)
        {
            uint total = 0;
            int i = 0;
            for (; i + 1 < length; i += 2) total += (uint)(data[i] << 8 | data[i + 1]);
            if (i < length) total += (uint)(data[i] << 8);
            while ((total >> 16) != 0) total = (total & 0xFFFF) + (total >> 16);
            return (ushort)~total;
        }

        static void Put16(byte[] b, int at, int value) { b[at] = (byte)(value >> 8); b[at + 1] = (byte)value; }
        static void Put32(byte[] b, int at, uint value)
        {
            b[at] = (byte)(value >> 24); b[at + 1] = (byte)(value >> 16); b[at + 2] = (byte)(value >> 8); b[at + 3] = (byte)value;
        }

        public static int Read16(byte[] b, int at) { return b[at] << 8 | b[at + 1]; }
        public static uint Read32(byte[] b, int at) { return (uint)b[at] << 24 | (uint)b[at + 1] << 16 | (uint)b[at + 2] << 8 | b[at + 3]; }

        static ushort TransportChecksum(byte[] src, byte[] dst, byte proto, byte[] segment)
        {
            var all = new byte[12 + segment.Length];
            Array.Copy(src, 0, all, 0, 4);
            Array.Copy(dst, 0, all, 4, 4);
            all[9] = proto;
            Put16(all, 10, segment.Length);
            Array.Copy(segment, 0, all, 12, segment.Length);
            return Checksum(all, all.Length);
        }

        static byte[] Ip(byte[] src, byte[] dst, byte proto, byte[] payload)
        {
            var packet = new byte[20 + payload.Length];
            packet[0] = 0x45;
            Put16(packet, 2, packet.Length);
            packet[6] = 0x40;
            packet[8] = 64;
            packet[9] = proto;
            Array.Copy(src, 0, packet, 12, 4);
            Array.Copy(dst, 0, packet, 16, 4);
            Put16(packet, 10, Checksum(packet, 20));
            Array.Copy(payload, 0, packet, 20, payload.Length);
            return packet;
        }

        public static byte[] Udp(byte[] src, int sport, byte[] dst, int dport, byte[] data, int length)
        {
            var segment = new byte[8 + length];
            Put16(segment, 0, sport);
            Put16(segment, 2, dport);
            Put16(segment, 4, segment.Length);
            Array.Copy(data, 0, segment, 8, length);
            ushort value = TransportChecksum(src, dst, 17, segment);
            Put16(segment, 6, value == 0 ? 0xFFFF : value);
            return Ip(src, dst, 17, segment);
        }

        public static byte[] Tcp(byte[] src, int sport, byte[] dst, int dport, uint seq, uint ack, byte flags, byte[] data, bool mss)
        {
            int options = mss ? 4 : 0;
            int dataLength = data == null ? 0 : data.Length;
            var segment = new byte[20 + options + dataLength];
            Put16(segment, 0, sport);
            Put16(segment, 2, dport);
            Put32(segment, 4, seq);
            Put32(segment, 8, ack);
            segment[12] = (byte)(((20 + options) / 4) << 4);
            segment[13] = flags;
            Put16(segment, 14, 16384);
            if (mss)
            {
                segment[20] = 2;
                segment[21] = 4;
                Put16(segment, 22, Engine.TcpMss);
            }
            if (dataLength > 0) Array.Copy(data, 0, segment, 20 + options, dataLength);
            Put16(segment, 16, TransportChecksum(src, dst, 6, segment));
            return Ip(src, dst, 6, segment);
        }

        /// 板子只需要访问公网，不让它碰这台电脑所在的局域网。
        public static bool IsPublic(byte[] ip)
        {
            byte a = ip[0], b = ip[1], c = ip[2];
            if (a == 0 || a == 10 || a == 127 || a >= 224) return false;
            if (a == 100 && b >= 64 && b <= 127) return false;
            if (a == 169 && b == 254) return false;
            if (a == 172 && b >= 16 && b <= 31) return false;
            if (a == 192 && b == 168) return false;
            if (a == 192 && b == 0 && (c == 0 || c == 2)) return false;
            if (a == 198 && (b == 18 || b == 19)) return false;
            if (a == 198 && b == 51 && c == 100) return false;
            if (a == 203 && b == 0 && c == 113) return false;
            return true;
        }
    }

    /// 替板子维持一条 TCP 连接。板子一侧是 lwIP，这里只实现转发需要的最小状态机。
    class TcpFlow
    {
        public readonly Socket Socket;
        readonly Engine engine;
        readonly string key;
        readonly int sport, dport;
        readonly byte[] dst;
        uint rcvNxt, sndUna, sndNxt;
        readonly uint iss;
        int peerWindow;
        readonly List<byte> unacked = new List<byte>();
        readonly List<byte> toRemote = new List<byte>();
        public bool Connected;
        bool established, remoteEof, boardFin, hasFin;
        uint finSeq;
        DateTime lastSend, lastActivity = DateTime.UtcNow;
        int retransmits;
        public bool Closed;
        readonly byte[] buffer = new byte[Engine.TcpMss * 4];

        public TcpFlow(Engine engine, string key, int sport, byte[] dst, int dport, uint seq, int window)
        {
            this.engine = engine;
            this.key = key;
            this.sport = sport;
            this.dst = dst;
            this.dport = dport;
            rcvNxt = unchecked(seq + 1);
            iss = (uint)new Random(Guid.NewGuid().GetHashCode()).Next();
            sndUna = sndNxt = iss;
            peerWindow = window;
            Socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
            Socket.NoDelay = true;
            Socket.Blocking = false;
            try { Socket.Connect(new IPAddress(dst), dport); }
            catch (SocketException error)
            {
                if (error.SocketErrorCode != SocketError.WouldBlock) throw;
            }
        }

        int SendWindow { get { return Math.Min(peerWindow, Engine.TcpMaxInflight); } }
        public bool WantsRead { get { return Connected && !remoteEof && unacked.Count < SendWindow; } }
        public bool WantsWrite { get { return !Connected || toRemote.Count > 0; } }

        void Emit(uint seq, byte flags, byte[] data, bool mss)
        {
            engine.SendPacket(Packets.Tcp(dst, dport, Packets.BoardIP, sport, seq, rcvNxt, flags, data, mss));
        }

        public void OnConnected()
        {
            lastActivity = DateTime.UtcNow;
            Connected = true;
            sndNxt = unchecked(iss + 1);
            Emit(iss, Packets.SYN | Packets.ACK, null, true);
            lastSend = DateTime.UtcNow;
        }

        public void OnWritable()
        {
            lastActivity = DateTime.UtcNow;
            FlushToRemote();
        }

        void FlushToRemote()
        {
            if (toRemote.Count == 0) return;
            try
            {
                int sent = Socket.Send(toRemote.ToArray());
                toRemote.RemoveRange(0, sent);
            }
            catch (SocketException error)
            {
                if (error.SocketErrorCode != SocketError.WouldBlock) { Reset(); return; }
            }
            if (toRemote.Count == 0 && boardFin) ShutdownRemote();
        }

        void ShutdownRemote()
        {
            try { Socket.Shutdown(SocketShutdown.Send); } catch (SocketException) { }
        }

        public void OnReadable()
        {
            lastActivity = DateTime.UtcNow;
            int room = SendWindow - unacked.Count;
            if (room <= 0) return;
            int count;
            try { count = Socket.Receive(buffer, Math.Min(room, buffer.Length), SocketFlags.None); }
            catch (SocketException error)
            {
                if (error.SocketErrorCode != SocketError.WouldBlock) Reset();
                return;
            }
            if (count == 0)
            {
                remoteEof = true;
                if (unacked.Count == 0) SendFin();
                return;
            }
            for (int start = 0; start < count; start += Engine.TcpMss)
            {
                int length = Math.Min(Engine.TcpMss, count - start);
                var piece = new byte[length];
                Array.Copy(buffer, start, piece, 0, length);
                Emit(sndNxt, Packets.ACK | Packets.PSH, piece, false);
                sndNxt = unchecked(sndNxt + (uint)length);
            }
            for (int i = 0; i < count; i++) unacked.Add(buffer[i]);
            lastSend = DateTime.UtcNow;
            retransmits = 0;
        }

        void SendFin()
        {
            if (hasFin) return;
            hasFin = true;
            finSeq = sndNxt;
            Emit(sndNxt, Packets.FIN | Packets.ACK, null, false);
            sndNxt = unchecked(sndNxt + 1);
            lastSend = DateTime.UtcNow;
        }

        public void OnPacket(uint seq, uint ackNumber, byte flags, int window, byte[] data, int offset, int length)
        {
            lastActivity = DateTime.UtcNow;
            peerWindow = window;
            if ((flags & Packets.RST) != 0) { Close(); return; }
            if ((flags & Packets.SYN) != 0)
            {
                // 板子重发 SYN：连接已建立就再回一次，否则等连接结果。
                if (Connected && !established) Emit(iss, Packets.SYN | Packets.ACK, null, true);
                return;
            }
            if ((flags & Packets.ACK) != 0)
            {
                established = true;
                uint acked = unchecked(ackNumber - sndUna);
                if (acked > 0 && acked <= unchecked(sndNxt - sndUna))
                {
                    retransmits = 0;
                    lastSend = DateTime.UtcNow;
                    long dataAcked = acked;
                    if (sndUna == iss) dataAcked -= 1;   // 第一个 ACK 确认的是 SYN，不占数据字节
                    sndUna = ackNumber;
                    int remove = (int)Math.Min(Math.Max(dataAcked, 0), unacked.Count);
                    if (remove > 0) unacked.RemoveRange(0, remove);
                }
            }
            if (length > 0)
            {
                if (seq == rcvNxt)
                {
                    for (int i = 0; i < length; i++) toRemote.Add(data[offset + i]);
                    rcvNxt = unchecked(rcvNxt + (uint)length);
                }
                Emit(sndNxt, Packets.ACK, null, false);   // 乱序或重发也回 ACK，让对方知道进度
            }
            if ((flags & Packets.FIN) != 0 && unchecked(seq + (uint)length) == rcvNxt)
            {
                rcvNxt = unchecked(rcvNxt + 1);
                boardFin = true;
                Emit(sndNxt, Packets.ACK, null, false);
                if (toRemote.Count == 0) ShutdownRemote();
            }
            if (remoteEof && unacked.Count == 0) SendFin();
            if (hasFin && boardFin && sndUna == sndNxt) { Close(); return; }
            if (Connected) FlushToRemote();
        }

        public void Tick(DateTime now)
        {
            if ((now - lastActivity).TotalSeconds > Engine.TcpIdleSeconds) { Reset(); return; }
            if (!Connected || sndNxt == sndUna || (now - lastSend).TotalSeconds < 1.0) return;
            retransmits++;
            if (retransmits > Engine.TcpMaxRetransmits) { Reset(); return; }
            lastSend = now;
            if (sndUna == iss) Emit(iss, Packets.SYN | Packets.ACK, null, true);
            else if (unacked.Count > 0) Emit(sndUna, Packets.ACK | Packets.PSH, unacked.Take(Engine.TcpMss).ToArray(), false);
            else if (hasFin) Emit(finSeq, Packets.FIN | Packets.ACK, null, false);
        }

        public void Reset()
        {
            Emit(sndNxt, Packets.RST | Packets.ACK, null, false);
            Close();
        }

        public void Close()
        {
            if (Closed) return;
            Closed = true;
            Socket.Close();
            engine.TcpFlows.Remove(key);
        }
    }

    class UdpFlow
    {
        public readonly Socket Socket;
        readonly Engine engine;
        readonly string key;
        readonly int sport, dport;
        readonly byte[] replyFrom;
        readonly IPEndPoint upstream;
        DateTime lastActivity = DateTime.UtcNow;
        readonly byte[] buffer = new byte[4096];
        public bool Closed;

        public UdpFlow(Engine engine, string key, int sport, byte[] replyFrom, int dport, IPEndPoint upstream)
        {
            this.engine = engine;
            this.key = key;
            this.sport = sport;
            this.replyFrom = replyFrom;
            this.dport = dport;
            this.upstream = upstream;
            Socket = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp);
            Socket.Blocking = false;
            Socket.Bind(new IPEndPoint(IPAddress.Any, 0));
            // Windows 上对方端口不通时，下一次收包会报 10054。关掉这个行为，免得影响这条流。
            const int SIO_UDP_CONNRESET = -1744830452;
            Socket.IOControl(SIO_UDP_CONNRESET, new byte[] { 0, 0, 0, 0 }, null);
        }

        public void Send(byte[] data, int offset, int length)
        {
            lastActivity = DateTime.UtcNow;
            try { Socket.SendTo(data, offset, length, SocketFlags.None, upstream); }
            catch (SocketException) { }
        }

        public void OnReadable()
        {
            lastActivity = DateTime.UtcNow;
            try
            {
                int count = Socket.Receive(buffer);
                // 回包的源地址用板子发出时的目的地址（DNS 时是 10.77.0.1）。
                engine.SendPacket(Packets.Udp(replyFrom, dport, Packets.BoardIP, sport, buffer, count));
            }
            catch (SocketException) { }
        }

        public void Tick(DateTime now)
        {
            if ((now - lastActivity).TotalSeconds > 180) Close();
        }

        public void Close()
        {
            if (Closed) return;
            Closed = true;
            Socket.Close();
            engine.UdpFlows.Remove(key);
        }
    }

    class Engine
    {
        public const int TcpMss = 1200;
        public const int TcpMaxInflight = 8192;   // 板子内存有限，发给它的数据不能太多
        public const int TcpMaxRetransmits = 12;
        public const double TcpIdleSeconds = 3900;   // 比服务器长连接的超时更长
        const int MaxFlows = 64;
        static readonly byte[] Bye = Encoding.ASCII.GetBytes("{\"t\":\"bye\"}");

        public readonly Dictionary<string, TcpFlow> TcpFlows = new Dictionary<string, TcpFlow>();
        public readonly Dictionary<string, UdpFlow> UdpFlows = new Dictionary<string, UdpFlow>();
        public event Action<string, Problem?> StateChanged;   // 串口名（已连接）或原因（未连接）
        public event Action<Dictionary<string, object>> LogReceived;   // 板子发来的短信或通话记录
        public event Action<bool> FallbackChanged;   // 线路太差，板子暂时走 4G
        public event Action<string> DebugLine;   // 板子的脚本日志
        public event Action<Dictionary<string, object>> BoardInfo;   // 板子握手回的型号、脚本版本、当前线路、有没有 Wi‑Fi
        public event Action<Dictionary<string, object>> SetupReply;   // 配 Wi‑Fi 的回复（扫描结果、试连进度）
        readonly ConcurrentQueue<byte[]> outbox = new ConcurrentQueue<byte[]>();
        public volatile bool RecordEnabled;
        /// 关掉桥接：问候里带 bridge=0，板子（2.4.1 起）照常收发日志、配 Wi‑Fi，但不把这台电脑当上网线路。
        public volatile bool BridgeEnabled = true;
        public long BytesForwarded;

        readonly object gate = new object();
        readonly bool allowPrivate;
        readonly string testLink;
        readonly int dnsPort;
        readonly byte[] dnsAddress;
        string selectedPort;
        bool stopRequested;
        Thread thread;
        ILink link;
        string lastReported = "";
        bool fallback;
        byte[] CurrentHello
        {
            get
            {
                return Encoding.ASCII.GetBytes("{\"t\":\"hello\",\"os\":\"windows\",\"v\":\"1.7.0\",\"dbg\":1"
                    + (RecordEnabled ? ",\"log\":1" : "") + (BridgeEnabled ? "" : ",\"bridge\":0") + "}");
            }
        }

        public Engine(string selectedPort, string testLink, bool allowPrivate, int dnsPort)
        {
            this.selectedPort = selectedPort;
            this.testLink = testLink;
            this.allowPrivate = allowPrivate;
            this.dnsPort = dnsPort == 0 ? 53 : dnsPort;
            dnsAddress = allowPrivate && testLink != null ? IPAddress.Parse(testLink.Split(new[] { ':' })[0]).GetAddressBytes() : new byte[] { 223, 5, 5, 5 };
        }

        bool Stopping { get { lock (gate) return stopRequested; } }
        string Selected { get { lock (gate) return selectedPort; } }

        /// 配 Wi‑Fi 命令（info / scan / wifi）：装进控制帧，由桥接线程发给板子。没连着板子时丢弃。
        public void SendSetup(Dictionary<string, object> command)
        {
            if (link == null) return;
            var message = new Dictionary<string, object>(command);
            message["t"] = "setup";
            outbox.Enqueue(Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(message)));
        }

        /// 手动选串口；null 表示自动识别。正在连着别的口时会先断开。
        public void SelectPort(string port) { lock (gate) selectedPort = port; }

        public void Start()
        {
            thread = new Thread(Run);
            thread.IsBackground = true;
            thread.Start();
        }

        /// 通知板子切回 4G 后停止。最多等 3 秒。
        public void Stop()
        {
            lock (gate) stopRequested = true;
            if (thread != null) thread.Join(3000);
        }

        void Report(string port, Problem? problem)
        {
            string text = port + "|" + problem;
            if (text == lastReported) return;
            lastReported = text;
            var handler = StateChanged;
            if (handler != null) handler(port, problem);
        }

        void Run()
        {
            while (!Stopping)
            {
                Problem problem;
                string path;
                ILink found = FindBoard(out path, out problem);
                if (found != null)
                {
                    link = found;
                    Report(path, null);
                    try { Session(found, path); }
                    catch (Exception) { }   // 串口断开：回到查找
                    CloseFlows();
                    SetFallback(false);
                    link = null;
                    byte[] stale;
                    while (outbox.TryDequeue(out stale)) { }
                    try { found.Dispose(); } catch (Exception) { }
                    continue;
                }
                Report(null, problem);
                for (int i = 0; i < 30 && !Stopping; i++) Thread.Sleep(100);
            }
            Report(null, null);
        }

        ILink FindBoard(out string path, out Problem problem)
        {
            path = null;
            string selected = Selected;
            List<SerialDevice> devices = selected == null && testLink == null ? Devices.List() : new List<SerialDevice>();
            List<string> ports;
            if (testLink != null) ports = new List<string> { testLink };
            else if (selected != null) ports = new List<string> { selected };
            else ports = devices.Where(d => !d.IsDownloadMode).Select(d => d.Port).ToList();

            if (selected != null || testLink != null) problem = Problem.SelectedNoAnswer;
            else if (devices.Count == 0) problem = Problem.NoPort;
            else if (ports.Count == 0) problem = Problem.DownloadMode;
            else problem = Problem.NoAnswer;

            foreach (string name in ports)
            {
                if (Stopping) return null;
                ILink candidate;
                try
                {
                    if (testLink != null) candidate = new TcpLink(testLink);
                    else candidate = new SerialLink(name);
                }
                catch (UnauthorizedAccessException)
                {
                    problem = selected != null ? Problem.SelectedUnavailable : Problem.PortBusy;
                    continue;
                }
                catch (Exception)
                {
                    if (selected != null || testLink != null) problem = Problem.SelectedUnavailable;
                    continue;
                }
                if (Handshake(candidate))
                {
                    path = name;
                    return candidate;
                }
                try { candidate.Dispose(); } catch (Exception) { }
            }
            return null;
        }

        bool Handshake(ILink candidate)
        {
            try
            {
                candidate.Write(Frame(0x5C, CurrentHello));
                var parser = new FrameParser();
                var deadline = DateTime.UtcNow.AddMilliseconds(1500);
                while (DateTime.UtcNow < deadline)
                {
                    bool ready = false;
                    foreach (var frame in parser.Feed(candidate.ReadAvailable()))
                    {
                        if (frame.Kind != 0x5C) continue;
                        // 板子会在回应之前补发开机日志，不能丢。
                        if (Encoding.UTF8.GetString(frame.Payload).Contains("\"t\":\"dbg\"")) HandleControl(frame.Payload);
                        else if (Encoding.ASCII.GetString(frame.Payload).Contains("\"ready\"")) { ready = true; HandleControl(frame.Payload); }
                    }
                    if (ready) return true;
                    Thread.Sleep(5);
                }
            }
            catch (Exception) { }
            return false;
        }

        void Session(ILink current, string path)
        {
            var parser = new FrameParser();
            DateTime lastHello = DateTime.MinValue, lastTick = DateTime.MinValue;
            while (true)
            {
                string selected = Selected;
                if (Stopping || (testLink == null && selected != null && selected != path))
                {
                    // 主动告诉板子桥接要停了，它马上换线；老脚本不认识也没关系，它 7 秒收不到问候也会换。
                    current.Write(Frame(0x5C, Bye));
                    current.Flush();
                    Thread.Sleep(200);
                    return;
                }
                DateTime now = DateTime.UtcNow;
                if ((now - lastHello).TotalSeconds >= 2)
                {
                    current.Write(Frame(0x5C, CurrentHello));
                    lastHello = now;
                }
                byte[] queued;
                while (outbox.TryDequeue(out queued)) current.Write(Frame(0x5C, queued));
                PollSockets();
                foreach (var frame in parser.Feed(current.ReadAvailable()))
                {
                    if (frame.Kind == 0x5A) HandlePacket(frame.Payload);
                    else if (frame.Kind == 0x5C) HandleControl(frame.Payload);
                }
                if ((now - lastTick).TotalMilliseconds >= 250)
                {
                    lastTick = now;
                    foreach (var flow in TcpFlows.Values.ToList()) flow.Tick(now);
                    foreach (var flow in UdpFlows.Values.ToList()) flow.Tick(now);
                }
            }
        }

        void SetFallback(bool value)
        {
            if (value == fallback) return;
            fallback = value;
            var handler = FallbackChanged;
            if (handler != null) handler(value);
        }

        void HandleControl(byte[] payload)
        {
            Dictionary<string, object> message;
            try
            {
                var parser = new JavaScriptSerializer { MaxJsonLength = 65536 };
                message = parser.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(payload));
            }
            catch (Exception) { return; }
            if (message == null) return;
            object kind;
            if (!message.TryGetValue("t", out kind)) return;
            if ((kind as string) == "ready")
            {
                object value;
                SetFallback(message.TryGetValue("fallback", out value) && value is bool && (bool)value);
                var info = BoardInfo;
                if (info != null) info(message);
            }
            else if ((kind as string) == "setup")
            {
                object reply;
                var handler = SetupReply;
                if (handler != null && message.TryGetValue("r", out reply) && reply is Dictionary<string, object>)
                    handler((Dictionary<string, object>)reply);
            }
            else if ((kind as string) == "dbg")
            {
                object line;
                var handler = DebugLine;
                if (handler != null && message.TryGetValue("m", out line) && line != null) handler(line.ToString());
            }
            else if ((kind as string) == "log" && RecordEnabled)
            {
                var handler = LogReceived;
                if (handler != null) handler(message);
            }
        }

        void PollSockets()
        {
            var read = new List<Socket>();
            var write = new List<Socket>();
            var error = new List<Socket>();
            foreach (var flow in TcpFlows.Values)
            {
                if (flow.WantsRead) read.Add(flow.Socket);
                if (flow.WantsWrite) write.Add(flow.Socket);
                if (!flow.Connected) error.Add(flow.Socket);
            }
            foreach (var flow in UdpFlows.Values) read.Add(flow.Socket);
            if (read.Count + write.Count + error.Count == 0)
            {
                Thread.Sleep(2);
                return;
            }
            Socket.Select(read, write, error, 2000);
            foreach (var flow in TcpFlows.Values.ToList())
            {
                if (flow.Closed) continue;
                if (error.Contains(flow.Socket)) { flow.Reset(); continue; }
                if (write.Contains(flow.Socket))
                {
                    if (!flow.Connected) flow.OnConnected();
                    else flow.OnWritable();
                }
                if (!flow.Closed && read.Contains(flow.Socket)) flow.OnReadable();
            }
            foreach (var flow in UdpFlows.Values.ToList())
            {
                if (!flow.Closed && read.Contains(flow.Socket)) flow.OnReadable();
            }
        }

        void CloseFlows()
        {
            foreach (var flow in TcpFlows.Values.ToList()) flow.Close();
            foreach (var flow in UdpFlows.Values.ToList()) flow.Close();
        }

        public void SendPacket(byte[] packet)
        {
            Interlocked.Add(ref BytesForwarded, packet.Length);
            var current = link;
            if (current != null) current.Write(Frame(0x5A, packet));
        }

        bool Allowed(byte[] ip) { return allowPrivate || Packets.IsPublic(ip); }

        void HandlePacket(byte[] packet)
        {
            if (packet.Length < 20 || (packet[0] >> 4) != 4) return;
            Interlocked.Add(ref BytesForwarded, packet.Length);
            int header = (packet[0] & 15) * 4;
            int total = Math.Min(Packets.Read16(packet, 2), packet.Length);
            if (total <= header) return;
            var dst = new byte[4];
            Array.Copy(packet, 16, dst, 0, 4);
            if (packet[9] == 17 && total - header >= 8) HandleUdp(dst, packet, header, total);
            else if (packet[9] == 6 && total - header >= 20) HandleTcp(dst, packet, header, total);
        }

        void HandleUdp(byte[] dst, byte[] packet, int start, int end)
        {
            int sport = Packets.Read16(packet, start), dport = Packets.Read16(packet, start + 2);
            IPEndPoint upstream;
            if (dst.SequenceEqual(Packets.BridgeIP))
            {
                if (dport != 53) return;
                upstream = new IPEndPoint(new IPAddress(dnsAddress), dnsPort);
            }
            else
            {
                if (!Allowed(dst)) return;
                upstream = new IPEndPoint(new IPAddress(dst), dport);
            }
            string key = sport + "|" + new IPAddress(dst) + "|" + dport;
            UdpFlow flow;
            if (!UdpFlows.TryGetValue(key, out flow))
            {
                if (UdpFlows.Count >= MaxFlows) return;
                flow = new UdpFlow(this, key, sport, dst, dport, upstream);
                UdpFlows[key] = flow;
            }
            flow.Send(packet, start + 8, end - start - 8);
        }

        void HandleTcp(byte[] dst, byte[] packet, int start, int end)
        {
            int sport = Packets.Read16(packet, start), dport = Packets.Read16(packet, start + 2);
            uint seq = Packets.Read32(packet, start + 4), ack = Packets.Read32(packet, start + 8);
            int offset = (packet[start + 12] >> 4) * 4;
            byte flags = packet[start + 13];
            int window = Packets.Read16(packet, start + 14);
            if (start + offset > end) return;
            int length = end - start - offset;
            string key = sport + "|" + new IPAddress(dst) + "|" + dport;
            TcpFlow flow;
            if (TcpFlows.TryGetValue(key, out flow))
            {
                flow.OnPacket(seq, ack, flags, window, packet, start + offset, length);
            }
            else if ((flags & Packets.SYN) != 0 && (flags & Packets.ACK) == 0)
            {
                TcpFlow created = null;
                if (Allowed(dst) && TcpFlows.Count < MaxFlows)
                {
                    try { created = new TcpFlow(this, key, sport, dst, dport, seq, window); }
                    catch (SocketException) { }
                }
                if (created != null) TcpFlows[key] = created;
                else SendPacket(Packets.Tcp(dst, dport, Packets.BoardIP, sport, 0, unchecked(seq + 1), Packets.RST | Packets.ACK, null, false));
            }
            else if ((flags & Packets.RST) == 0)
            {
                // 不认识的连接（比如桥接程序重启过）：告诉板子断开，它会重连。
                SendPacket(Packets.Tcp(dst, dport, Packets.BoardIP, sport, ack, unchecked(seq + (uint)length), Packets.RST | Packets.ACK, null, false));
            }
        }

        static byte[] Frame(byte kind, byte[] payload)
        {
            var frame = new byte[4 + payload.Length];
            frame[0] = 0xA5;
            frame[1] = kind;
            frame[2] = (byte)(payload.Length >> 8);
            frame[3] = (byte)payload.Length;
            Array.Copy(payload, 0, frame, 4, payload.Length);
            return frame;
        }
    }

    class Frame
    {
        public byte Kind;
        public byte[] Payload;
    }

    class FrameParser
    {
        readonly List<byte> buffer = new List<byte>();

        public List<Frame> Feed(byte[] data)
        {
            var frames = new List<Frame>();
            if (data.Length == 0) return frames;
            buffer.AddRange(data);
            int position = 0;
            while (buffer.Count - position >= 4)
            {
                if (buffer[position] != 0xA5 || (buffer[position + 1] != 0x5A && buffer[position + 1] != 0x5C))
                {
                    position++;
                    continue;
                }
                int length = buffer[position + 2] << 8 | buffer[position + 3];
                if (buffer.Count - position < 4 + length) break;
                var payload = new byte[length];
                buffer.CopyTo(position + 4, payload, 0, length);
                frames.Add(new Frame { Kind = buffer[position + 1], Payload = payload });
                position += 4 + length;
            }
            buffer.RemoveRange(0, position);
            return frames;
        }
    }

    /// 板子列表里的一行。展示文字已经在后台线程按当前语言填好，界面只负责显示和切换。
    class BoardEntry
    {
        public string Port;        // 串口名；null 表示「自动识别」这一伪行
        public bool IsAuto;
        public bool Connected;     // 引擎当前正在桥接的那块板（标绿）
        public bool Active;        // 当前选中的行（自动识别或指定串口，标粗）
        public string Status;      // 已本地化的状态文字
        public string Model = "";
        public string Version = "";
        public string Net = "";    // 已本地化的线路名，没有则为空
        public string PortLabel;   // 串口列显示的文字
    }

    /// 不影响主桥接线程的前提下，快速探一个串口是不是 SimVoice 板子、回了什么型号/版本/线路。
    static class BoardProbe
    {
        // bridge=0：只握手读型号/版本/线路，不把这台电脑当成板子的上网线路，避免探测影响板子选路。
        static readonly byte[] Hello = Encoding.ASCII.GetBytes("{\"t\":\"hello\",\"os\":\"windows\",\"v\":\"1.7.0\",\"dbg\":1,\"bridge\":0}");

        static byte[] Frame(byte kind, byte[] payload)
        {
            var frame = new byte[4 + payload.Length];
            frame[0] = 0xA5;
            frame[1] = kind;
            frame[2] = (byte)(payload.Length >> 8);
            frame[3] = (byte)payload.Length;
            Array.Copy(payload, 0, frame, 4, payload.Length);
            return frame;
        }

        /// 返回板子 ready 消息里的字段；没有回应返回 null。busy=true 表示串口被占用（打不开）。
        public static Dictionary<string, object> Probe(string port, out bool busy)
        {
            busy = false;
            SerialLink link;
            try { link = new SerialLink(port); }
            catch (UnauthorizedAccessException) { busy = true; return null; }
            catch (Exception) { return null; }
            try
            {
                link.Write(Frame(0x5C, Hello));
                var parser = new FrameParser();
                var deadline = DateTime.UtcNow.AddMilliseconds(1200);
                while (DateTime.UtcNow < deadline)
                {
                    foreach (var frame in parser.Feed(link.ReadAvailable()))
                    {
                        if (frame.Kind != 0x5C) continue;
                        Dictionary<string, object> message;
                        try { message = new JavaScriptSerializer { MaxJsonLength = 65536 }.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(frame.Payload)); }
                        catch (Exception) { continue; }
                        if (message == null) continue;
                        object kind;
                        if (message.TryGetValue("t", out kind) && (kind as string) == "ready") return message;
                    }
                    Thread.Sleep(20);
                }
            }
            catch (Exception) { }
            finally { try { link.Dispose(); } catch (Exception) { } }
            return null;
        }
    }

    // 桥接时的短信和通话记录，只保存在这台电脑，不上传。用 CSV 是为了能直接用 Excel 打开。
    static class Records
    {
        static readonly object FileGate = new object();
        public static string Folder = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SimVoiceBridge");
        public static string SmsPath { get { return Path.Combine(Folder, "sms.csv"); } }
        public static string CallsPath { get { return Path.Combine(Folder, "calls.csv"); } }
        public const int DisplayLimit = 1000;

        static string Text(Dictionary<string, object> item, string name)
        {
            object value;
            return item.TryGetValue(name, out value) && value != null ? Convert.ToString(value, CultureInfo.InvariantCulture) : "";
        }

        static int Number(Dictionary<string, object> item, string name)
        {
            int result;
            return int.TryParse(Text(item, name), NumberStyles.Integer, CultureInfo.InvariantCulture, out result) ? Math.Max(result, 0) : 0;
        }

        /// 短信内容是别人能控制的。开头是公式符号时加单引号，防止用 Excel 打开时被当成公式执行。
        public static string Safe(string value)
        {
            if (value.Length == 0 || "=+-@\t\r".IndexOf(value[0]) < 0) return value;
            if (value[0] == '+' && value.Skip(1).All(char.IsDigit)) return value;
            return "'" + value;
        }

        public static string Unsafe(string value)
        {
            return value.Length > 1 && value[0] == '\'' && "=+-@\t\r".IndexOf(value[1]) >= 0 ? value.Substring(1) : value;
        }

        static string Field(string value)
        {
            value = Safe(value);
            return value.IndexOfAny(new[] { ',', '"', '\n', '\r' }) < 0 ? value : "\"" + value.Replace("\"", "\"\"") + "\"";
        }

        static void Append(string path, string header, params string[] fields)
        {
            lock (FileGate)
            {
                Directory.CreateDirectory(Folder);
                bool isNew = !File.Exists(path);
                using (var writer = new StreamWriter(path, true, new UTF8Encoding(true)))
                {
                    if (isNew) writer.Write(header + "\r\n");
                    writer.Write(string.Join(",", fields.Select(Field).ToArray()) + "\r\n");
                }
            }
        }

        public static void Add(Dictionary<string, object> item)
        {
            try
            {
                string kind = Text(item, "k");
                string direction = Text(item, "dir");
                if (kind == "sms")
                {
                    object sent;
                    bool failed = direction == "out" && item.TryGetValue("ok", out sent) && sent is bool && !(bool)sent;
                    string label = direction == "in" ? "收到" : failed ? "发出（未确认）" : "发出";
                    Append(SmsPath, "时间,方向,号码,内容", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss"), label, Text(item, "num"), Text(item, "body"));
                }
                else if (kind == "call")
                {
                    object answered;
                    bool connected = item.TryGetValue("ans", out answered) && answered is bool && (bool)answered;
                    Append(CallsPath, "时间,方向,号码,时长（秒）,状态", DateTime.Now.AddSeconds(-Number(item, "age")).ToString("yyyy-MM-dd HH:mm:ss"),
                        direction == "in" ? "呼入" : "呼出", Text(item, "num"), Number(item, "dur").ToString(CultureInfo.InvariantCulture), connected ? "已接通" : "未接通");
                }
            }
            catch (Exception) { }   // 记录失败不能影响桥接
        }

        /// 读取时跳过表头，最新的在最前面。
        public static List<string[]> Read(string path)
        {
            var rows = new List<string[]>();
            string text;
            try
            {
                lock (FileGate)
                {
                    if (!File.Exists(path)) return rows;
                    text = File.ReadAllText(path, Encoding.UTF8);
                }
            }
            catch (Exception) { return rows; }
            var row = new List<string>();
            var field = new StringBuilder();
            bool quoted = false;
            for (int i = 0; i < text.Length; i++)
            {
                char c = text[i];
                if (quoted)
                {
                    if (c != '"') field.Append(c);
                    else if (i + 1 < text.Length && text[i + 1] == '"') { field.Append('"'); i++; }
                    else quoted = false;
                }
                else if (c == '"') quoted = true;
                else if (c == ',') { row.Add(Unsafe(field.ToString())); field.Clear(); }
                else if (c == '\n')
                {
                    row.Add(Unsafe(field.ToString()));
                    field.Clear();
                    rows.Add(row.ToArray());
                    row.Clear();
                }
                else if (c != '\r') field.Append(c);
            }
            if (rows.Count > 0) rows.RemoveAt(0);
            rows.Reverse();
            return rows.Count > DisplayLimit ? rows.GetRange(0, DisplayLimit) : rows;
        }

        public static void Clear()
        {
            lock (FileGate)
            {
                File.Delete(SmsPath);
                File.Delete(CallsPath);
            }
        }
    }

    // 双击托盘图标打开的窗口：状态、设置和记录都在这里。关掉窗口只是隐藏，桥接继续运行。
    // 线路测速：从这台电脑测到各台语音服务器的线路质量。板子走电脑时，它的语音和 HTTPS 都经这台电脑出去。
    // 不用 SIP 探测：服务器的 fail2ban 会把没登录的 SIP 请求记成攻击，几次就封掉这台电脑的 IP。
    // 只用 ping（看丢包和延迟）和主控的 HTTPS 请求，都不经过系统代理，和桥接转发的路径一致。
    class SpeedServer
    {
        public readonly string Name, Host;
        public readonly bool IsMain;   // 主控：短信、设置、心跳的 HTTPS 都走它，额外测 HTTPS
        public SpeedServer(string name, string host, bool isMain) { Name = name; Host = host; IsMain = isMain; }
    }

    /// 节点列表登录后从主控拿（GET /v1/voice/nodes）：换节点、改名只改主控，不用重新打包。
    /// 没登录或主控连不上时用打包时带的 SpeedServers.All。
    static class NodeList
    {
        public static SpeedServer[] Current = SpeedServers.All;
        public static string ApiHost = new Uri(ScriptSync.DefaultServer).Host;   // 短信和心跳的 HTTPS 测这个

        public static bool Refresh()
        {
            string server = Settings.Server ?? ScriptSync.DefaultServer, token = Settings.Token;
            if (token == null) return false;
            try
            {
                ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072;
                var request = (HttpWebRequest)WebRequest.Create(server.TrimEnd('/') + "/v1/voice/nodes");
                request.Proxy = null;
                request.Timeout = 8000;
                request.ReadWriteTimeout = 8000;
                request.Headers["Authorization"] = "Bearer " + token;
                using (var response = request.GetResponse())
                using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                {
                    var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                    var items = data["items"] as System.Collections.ArrayList;
                    var list = new List<SpeedServer>();
                    foreach (Dictionary<string, object> item in items)
                    {
                        string name = item["name"] as string, host = item["host"] as string;
                        if (string.IsNullOrEmpty(name) || string.IsNullOrEmpty(host) || Uri.CheckHostName(host) != UriHostNameType.Dns) continue;
                        list.Add(new SpeedServer(name, host, item.ContainsKey("main") && item["main"] is bool && (bool)item["main"]));
                    }
                    if (list.Count == 0) return false;
                    object api;
                    if (data.TryGetValue("api_host", out api) && api is string && Uri.CheckHostName((string)api) == UriHostNameType.Dns) ApiHost = (string)api;
                    Current = list.ToArray();
                    return true;
                }
            }
            catch (Exception) { return false; }
        }
    }

    static class SpeedTest
    {
        const int PingCount = 20;
        const int HttpsCount = 5;
        static readonly bool Chinese = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "zh";
        static string T(string chinese, string english) { return Chinese ? chinese : english; }

        // 0 好，1 一般，2 差
        static string Label(int quality)
        {
            if (quality == 0) return T("好", "Good");
            if (quality == 1) return T("一般（通话可能偶尔断续）", "Fair (calls may break up now and then)");
            return T("差（不适合走这条线路）", "Poor (not suitable for this route)");
        }

        /// 测一台服务器，每得到一行结果就回调一次。在后台线程调用，会阻塞十几秒。
        public static void Run(SpeedServer server, Action<string> output)
        {
            output("== " + server.Name + "  " + server.Host);
            IPAddress[] addresses;
            try { addresses = Dns.GetHostAddresses(server.Host).Where(a => a.AddressFamily == AddressFamily.InterNetwork).ToArray(); }
            catch (Exception) { addresses = new IPAddress[0]; }
            if (addresses.Length == 0)
            {
                output(T("  域名解析失败：这台电脑查不到这个域名", "  DNS lookup failed on this computer"));
                return;
            }
            output(T("  解析到：", "  Resolves to: ") + string.Join(", ", addresses.Select(a => a.ToString())));

            int worst = 0;
            var times = new List<long>();
            int sent = 0;
            using (var ping = new System.Net.NetworkInformation.Ping())
            {
                for (int i = 0; i < PingCount; i++)
                {
                    sent++;
                    try
                    {
                        var reply = ping.Send(addresses[0], 1000);
                        if (reply.Status == System.Net.NetworkInformation.IPStatus.Success) times.Add(reply.RoundtripTime);
                    }
                    catch (Exception) { }
                    Thread.Sleep(200);
                }
            }
            double loss = (sent - times.Count) * 100.0 / sent;
            string line = T("  Ping：发 ", "  Ping: sent ") + sent + T(" 收 ", ", received ") + times.Count +
                          T("，丢包 ", ", ") + loss.ToString("0") + T("%", "% loss");
            int voice = 2;
            if (times.Count > 0)
            {
                double average = times.Average();
                line += T("，平均 ", ", avg ") + average.ToString("0") + T(" ms，最慢 ", " ms, max ") + times.Max() + " ms";
                if (loss == 0 && average < 200) voice = 0;
                else if (loss <= 5 && average < 350) voice = 1;
            }
            output(line);
            output(T("  语音线路：", "  Voice: ") + Label(voice));
            worst = Math.Max(worst, voice);

            if (server.IsMain)
            {
                var done = new List<double>();
                for (int i = 0; i < HttpsCount; i++)
                {
                    double elapsed;
                    if (Https(NodeList.ApiHost, out elapsed)) done.Add(elapsed);
                }
                line = Chinese ? "  HTTPS：" + HttpsCount + " 次成功 " + done.Count + " 次" : "  HTTPS: " + done.Count + " of " + HttpsCount + " succeeded";
                if (done.Count > 0)
                    line += T("，平均 ", ", avg ") + done.Average().ToString("0.0") + T(" 秒，最慢 ", " s, max ") + done.Max().ToString("0.0") + T(" 秒", " s");
                output(line);
                int https;
                if (done.Count < HttpsCount) https = done.Count >= HttpsCount - 1 && done.Count > 0 ? 1 : 2;
                else https = done.Average() < 1.5 ? 0 : (done.Average() < 4 ? 1 : 2);
                output(T("  短信和心跳（" + NodeList.ApiHost + "）：", "  SMS and heartbeat (" + NodeList.ApiHost + "): ") + Label(https));
                worst = Math.Max(worst, https);
            }
            output(T("  结论：", "  Overall: ") + Label(worst));
        }

        /// 每次都新建连接（含 TLS 握手），和板子每次请求的情况一致。任何 HTTP 状态码都算连通。
        static bool Https(string host, out double seconds)
        {
            seconds = 0;
            ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072;   // TLS 1.2
            var watch = Stopwatch.StartNew();
            try
            {
                var request = (HttpWebRequest)WebRequest.Create("https://" + host + "/");
                request.Proxy = null;          // 不走系统代理
                request.KeepAlive = false;
                request.Timeout = 15000;
                request.ReadWriteTimeout = 15000;
                request.CachePolicy = new System.Net.Cache.RequestCachePolicy(System.Net.Cache.RequestCacheLevel.NoCacheNoStore);
                using (var response = (HttpWebResponse)request.GetResponse()) { }
            }
            catch (WebException error)
            {
                if (error.Response == null) return false;   // 连不上或超时
                error.Response.Close();                       // 401、404 等也说明线路通
            }
            catch (Exception) { return false; }
            seconds = watch.Elapsed.TotalSeconds;
            return true;
        }
    }

    class MainWindow : Form
    {
        class PortChoice
        {
            public string Port, Title;
            public override string ToString() { return Title; }
        }

        readonly Label status = new Label { AutoSize = true, Font = new Font(SystemFonts.MessageBoxFont, FontStyle.Bold) };
        readonly Label traffic = new Label { AutoSize = true };
        readonly Label board = new Label { AutoSize = true };
        // Wi‑Fi 设置页（只对有 Wi‑Fi 的板子可用）
        readonly Label wifiNote = new Label { AutoSize = true, ForeColor = SystemColors.GrayText };
        readonly Button wifiScan = new Button { AutoSize = true };
        readonly ListView wifiList = NewList();
        readonly TextBox wifiName = new TextBox();
        readonly TextBox wifiPassword = new TextBox { UseSystemPasswordChar = true };
        readonly CheckBox wifiOpen = new CheckBox { AutoSize = true };
        readonly Button wifiConnect = new Button { AutoSize = true };
        readonly Label wifiState = new Label { AutoSize = true };
        Panel wifiPanel;
        bool wifiBusy;
        readonly ComboBox ports = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 320 };
        readonly CheckBox bridgeBox = new CheckBox { AutoSize = true };
        readonly Label bridgeHint = new Label { AutoSize = true, ForeColor = Color.SteelBlue, Visible = false };
        // 脚本同步页
        readonly TextBox syncServer = new TextBox();
        readonly TextBox syncEmail = new TextBox();
        readonly TextBox syncPassword = new TextBox { UseSystemPasswordChar = true };
        readonly Button syncLogin = new Button { AutoSize = true };
        readonly Button syncLogout = new Button { AutoSize = true };
        readonly Label syncAccount = new Label { AutoSize = true };
        bool syncLoggingIn;
        readonly TextBox syncFolder = new TextBox { ReadOnly = true };
        readonly CheckBox syncAuto = new CheckBox { AutoSize = true };
        readonly TextBox syncLog = new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, Dock = DockStyle.Fill, BackColor = SystemColors.Window };
        readonly CheckBox login = new CheckBox { AutoSize = true };
        readonly CheckBox awake = new CheckBox { AutoSize = true };
        readonly CheckBox record = new CheckBox { AutoSize = true };
        readonly ListView smsList = NewList();
        readonly ListView callList = NewList();
        readonly ListView boardsList = NewList();
        readonly TextBox logBox = new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Both, WordWrap = false, Dock = DockStyle.Fill, BackColor = SystemColors.Window, MaxLength = 0 };
        public bool AllowClose;

        public event Action<string> PortChosen;
        public event Action SettingsChanged;
        public event Action QuitRequested;
        public event Action LogCleared;
        public event Action WifiScanRequested;
        public event Action<string, string> WifiSubmitted;   // 名称、密码（开放网络为空）
        public event Action<bool> BridgeToggled;
        public event Action SyncNowRequested;
        public event Action BoardRefreshRequested;   // 板子页：刷新列表
        public event Action Hidden;                  // 窗口收进托盘时触发（用来暂停后台扫描）

        static ListView NewList()
        {
            return new ListView { View = View.Details, FullRowSelect = true, Dock = DockStyle.Fill, HeaderStyle = ColumnHeaderStyle.Nonclickable, ShowItemToolTips = true };
        }

        public MainWindow(Func<string, string, string> t, Icon appIcon)
        {
            Text = AppName.Display;
            Icon = appIcon;
            Font = SystemFonts.MessageBoxFont;
            // 按屏幕缩放比例放大，否则高分屏上窗口太小，内容列会被挤出去。不能超出屏幕可用区域。
            float scale;
            using (var graphics = CreateGraphics()) scale = graphics.DpiX / 96F;
            Rectangle area = Screen.FromPoint(Cursor.Position).WorkingArea;
            MinimumSize = new Size(Math.Min((int)(520 * scale), area.Width), Math.Min((int)(420 * scale), area.Height));
            Size = new Size(Math.Min((int)(720 * scale), area.Width), Math.Min((int)(560 * scale), area.Height));
            StartPosition = FormStartPosition.Manual;
            Location = new Point(area.Left + (area.Width - Width) / 2, area.Top + (area.Height - Height) / 2);
            ports.Width = (int)(320 * scale);

            login.Text = t("登录时启动", "Open at Login");
            awake.Text = t("连接时防止电脑休眠", "Keep PC Awake While Connected");
            record.Text = t("桥接时记录短信和通话", "Record SMS and Calls While Bridging");
            login.CheckedChanged += delegate { if (!refreshing) { Settings.OpenAtLogin = login.Checked; Changed(); } };
            awake.CheckedChanged += delegate { if (!refreshing) { Settings.KeepAwake = awake.Checked; Changed(); } };
            record.CheckedChanged += delegate { if (!refreshing) { Settings.RecordLogs = record.Checked; Changed(); } };
            bridgeBox.Text = t("桥接上网：板子可以经这台电脑上网", "Bridge: let the board use this PC's network");
            bridgeBox.CheckedChanged += delegate
            {
                if (refreshing) return;
                var handler = BridgeToggled;
                if (handler != null) handler(bridgeBox.Checked);
            };
            bridgeHint.MaximumSize = new Size((int)(660 * scale), 0);
            ports.DropDown += delegate { LoadPorts(t, null); };
            ports.SelectionChangeCommitted += delegate
            {
                var choice = ports.SelectedItem as PortChoice;
                var handler = PortChosen;
                if (choice != null && handler != null) handler(choice.Port);
            };

            var note = new Label { AutoSize = true, ForeColor = SystemColors.GrayText,
                Text = t("只在桥接运行时记录。记录只存在这台电脑，短信内容没有加密。", "Recorded only while bridging. Saved on this PC only; SMS text is not encrypted.") };
            var portRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false, Margin = new Padding(0, 6, 0, 2) };
            portRow.Controls.Add(new Label { AutoSize = true, Text = t("串口", "Serial Port"), Margin = new Padding(3, 7, 8, 0) });
            portRow.Controls.Add(ports);
            var top = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(10, 10, 10, 4) };
            board.Visible = false;
            top.Controls.AddRange(new Control[] { status, traffic, board, bridgeHint, portRow, bridgeBox, login, awake, record, note });

            AddColumns(smsList, t, new[] { t("时间", "Time"), t("方向", "Direction"), t("号码", "Number"), t("内容", "Text") }, new[] { 140, 80, 140, 290 });
            AddColumns(callList, t, new[] { t("时间", "Time"), t("方向", "Direction"), t("号码", "Number"), t("时长", "Duration"), t("状态", "Status") }, new[] { 140, 70, 170, 90, 90 });
            smsList.DoubleClick += delegate
            {
                if (smsList.SelectedItems.Count == 0) return;
                var item = smsList.SelectedItems[0];
                MessageBox.Show(this, item.SubItems[3].Text, item.SubItems[2].Text + "  " + item.SubItems[0].Text);
            };
            var tabs = new TabControl { Dock = DockStyle.Fill };
            var smsPage = new TabPage(t("短信", "SMS"));
            smsPage.Controls.Add(smsList);
            var callPage = new TabPage(t("通话", "Calls"));
            callPage.Controls.Add(callList);
            var logPage = new TabPage(t("串口日志", "Serial Log"));
            var clearLog = new Button { AutoSize = true, Text = t("清除日志", "Clear Log") };
            clearLog.Click += delegate
            {
                logBox.Clear();
                var handler = LogCleared;
                if (handler != null) handler();
            };
            var copyLog = new Button { AutoSize = true, Text = t("复制日志", "Copy Log") };
            copyLog.Click += delegate { if (logBox.TextLength > 0) Clipboard.SetText(logBox.Text); };
            var logButtons = new FlowLayoutPanel { Dock = DockStyle.Bottom, AutoSize = true, FlowDirection = FlowDirection.RightToLeft };
            logButtons.Controls.AddRange(new Control[] { clearLog, copyLog });
            logPage.Controls.Add(logBox);
            logPage.Controls.Add(logButtons);
            // 线路测速页
            var speedPage = new TabPage(t("线路测速", "Speed Test"));
            var speedServers = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = ports.Width };
            SpeedServer[] shown = null;
            Action fill = () =>
            {
                if (shown == NodeList.Current) return;
                shown = NodeList.Current;
                speedServers.Items.Clear();
                speedServers.Items.Add(t("全部服务器", "All Servers"));
                foreach (var server in shown) speedServers.Items.Add(server.Name + "  " + server.Host);
                speedServers.SelectedIndex = 0;
            };
            fill();
            // 每次打开这一页都去主控拿一次最新节点列表（后台拿，拿到就换下拉框）。
            speedPage.Enter += delegate
            {
                var fetch = new Thread(() => { if (NodeList.Refresh() && !IsDisposed) BeginInvoke(fill); });
                fetch.IsBackground = true;
                fetch.Start();
            };
            var speedButton = new Button { AutoSize = true, Text = t("开始测速", "Run Test") };
            var speedBox = new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Both, WordWrap = false, Dock = DockStyle.Fill, BackColor = SystemColors.Window, Font = new Font(FontFamily.GenericMonospace, SystemFonts.MessageBoxFont.Size) };
            var speedTop = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false };
            var speedRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            speedRow.Controls.Add(new Label { AutoSize = true, Text = t("服务器", "Server"), Margin = new Padding(3, 7, 8, 0) });
            speedRow.Controls.Add(speedServers);
            speedRow.Controls.Add(speedButton);
            speedTop.Controls.Add(speedRow);
            speedTop.Controls.Add(new Label { AutoSize = true, ForeColor = SystemColors.GrayText,
                Text = t("从这台电脑测到服务器的线路。板子走这台电脑的网络时，语音和短信走的就是这条线路。每台约 10 秒。",
                         "Tests the route from this PC to the server. When the board uses this PC's network, its calls and SMS take this route. About 10 s per server.") });
            speedButton.Click += delegate
            {
                int index = speedServers.SelectedIndex;
                var chosen = index <= 0 || shown == null || index > shown.Length ? shown : new[] { shown[index - 1] };
                speedButton.Enabled = false;
                speedServers.Enabled = false;
                speedBox.Clear();
                Action<string> append = line => { if (!IsDisposed) BeginInvoke((Action)(() => speedBox.AppendText(line + "\r\n"))); };
                var worker = new Thread(() =>
                {
                    foreach (var server in chosen)
                    {
                        try { SpeedTest.Run(server, append); } catch (Exception error) { append("  " + error.Message); }
                        append("");
                    }
                    if (!IsDisposed) BeginInvoke((Action)(() => { speedButton.Enabled = true; speedServers.Enabled = true; }));
                });
                worker.IsBackground = true;
                worker.Start();
            };
            speedPage.Controls.Add(speedBox);
            speedPage.Controls.Add(speedTop);
            // Wi‑Fi 设置页：板子用 USB 插着时，经同一个串口让板子扫描、试连 Wi‑Fi（成功才保存）。
            var wifiPage = new TabPage("Wi‑Fi");
            wifiScan.Text = t("扫描附近 Wi‑Fi", "Scan Wi‑Fi");
            wifiOpen.Text = t("开放网络（没有密码）", "Open network (no password)");
            wifiConnect.Text = t("让板子连这个 Wi‑Fi", "Connect the Board");
            wifiName.Width = ports.Width;
            wifiPassword.Width = ports.Width;
            AddColumns(wifiList, t, new[] { t("名称", "Name"), t("信号", "Signal"), t("频段", "Band") }, new[] { 260, 90, 120 });
            wifiList.SelectedIndexChanged += delegate { if (wifiList.SelectedItems.Count > 0) wifiName.Text = (string)wifiList.SelectedItems[0].Tag; };
            wifiOpen.CheckedChanged += delegate { wifiPassword.Enabled = !wifiOpen.Checked; if (wifiOpen.Checked) wifiPassword.Clear(); };
            wifiScan.Click += delegate
            {
                var handler = WifiScanRequested;
                if (handler == null) return;
                wifiBusy = true; UpdateWifiControls();
                wifiState.Text = t("正在扫描（约 10 秒）…", "Scanning (about 10 s)…");
                handler();
            };
            wifiConnect.Click += delegate
            {
                string name = wifiName.Text.Trim();
                string secret = wifiOpen.Checked ? "" : wifiPassword.Text;
                int nameBytes = Encoding.UTF8.GetByteCount(name), secretBytes = Encoding.UTF8.GetByteCount(secret);
                if (nameBytes < 1 || nameBytes > 32) { wifiState.Text = t("Wi‑Fi 名称要 1–32 字节", "Wi‑Fi name must be 1–32 bytes"); return; }
                if (!wifiOpen.Checked && (secretBytes < 8 || secretBytes > 63)) { wifiState.Text = t("密码要 8 到 63 位；没有密码请勾选开放网络", "Password must be 8–63 characters, or tick Open network"); return; }
                var handler = WifiSubmitted;
                if (handler == null) return;
                wifiBusy = true; UpdateWifiControls();
                wifiState.Text = t("已发给板子，正在试连（最长约 1 分钟）…", "Sent. The board is trying (up to about 1 minute)…");
                handler(name, secret);
            };
            var nameRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            nameRow.Controls.Add(new Label { AutoSize = true, Text = t("名称", "Name"), Margin = new Padding(3, 7, 8, 0), Width = 60 });
            nameRow.Controls.Add(wifiName);
            var passwordRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            passwordRow.Controls.Add(new Label { AutoSize = true, Text = t("密码", "Password"), Margin = new Padding(3, 7, 8, 0), Width = 60 });
            passwordRow.Controls.Add(wifiPassword);
            var wifiTop = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(4) };
            wifiTop.Controls.AddRange(new Control[] { wifiNote, wifiScan });
            var wifiBottom = new FlowLayoutPanel { Dock = DockStyle.Bottom, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(4) };
            wifiBottom.Controls.AddRange(new Control[] { nameRow, passwordRow, wifiOpen, wifiConnect, wifiState,
                new Label { AutoSize = true, ForeColor = SystemColors.GrayText,
                    Text = t("只支持 2.4 GHz。板子先试连，能连上服务器才保存；不通会保持原来的网络。", "2.4 GHz only. The board saves it only after it reaches the server; otherwise nothing changes.") } });
            wifiPanel = new Panel { Dock = DockStyle.Fill };
            wifiPanel.Controls.Add(wifiList);
            wifiPanel.Controls.Add(wifiBottom);
            wifiPanel.Controls.Add(wifiTop);
            wifiList.BringToFront();
            wifiPage.Controls.Add(wifiPanel);
            var syncPage = new TabPage(t("脚本同步", "Script Sync"));
            syncServer.Width = ports.Width;
            syncEmail.Width = ports.Width;
            syncPassword.Width = ports.Width;
            syncFolder.Width = ports.Width;
            syncLogin.Text = t("登录", "Sign in");
            syncLogout.Text = t("退出登录", "Sign out");
            syncAuto.Text = t("自动同步（每 15 秒检查一次）", "Sync automatically (every 15 s)");
            Func<string, Control, FlowLayoutPanel> row = (title, box) =>
            {
                var panel = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
                panel.Controls.Add(new Label { AutoSize = true, Text = title, Margin = new Padding(3, 7, 8, 0), Width = 60 });
                panel.Controls.Add(box);
                return panel;
            };
            var serverRow = row(t("服务器", "Server"), syncServer);
            var emailRow = row(t("邮箱", "Email"), syncEmail);
            var passwordRow2 = row(t("密码", "Password"), syncPassword);
            passwordRow2.Controls.Add(syncLogin);
            passwordRow2.Controls.Add(syncLogout);
            syncAccount.Margin = new Padding(3, 2, 3, 6);
            syncLogin.Click += delegate
            {
                string server = syncServer.Text, email = syncEmail.Text, password = syncPassword.Text;
                syncLoggingIn = true;
                syncAccount.Text = t("正在登录…", "Signing in…");
                UpdateAccount();
                ThreadPool.QueueUserWorkItem(delegate
                {
                    string error = ScriptSync.Login(server, email, password);
                    try
                    {
                        BeginInvoke(new Action(() =>
                        {
                            syncLoggingIn = false;
                            syncPassword.Text = "";
                            AppendSyncLog(DateTime.Now.ToString("HH:mm:ss") + "  " + (error == null ? t("登录成功，开始同步", "Signed in; syncing") : t("登录失败：", "Sign-in failed: ") + error));
                            UpdateAccount();
                            if (error == null) { var handler = SyncNowRequested; if (handler != null) handler(); }
                        }));
                    }
                    catch (InvalidOperationException) { }
                });
            };
            syncPassword.KeyDown += (sender, e) => { if (e.KeyCode == Keys.Enter && syncLogin.Enabled) { e.SuppressKeyPress = true; syncLogin.PerformClick(); } };
            syncLogout.Click += delegate
            {
                ScriptSync.Logout();
                AppendSyncLog(DateTime.Now.ToString("HH:mm:ss") + "  " + t("已退出登录（已下载的文件保留）", "Signed out (downloaded files kept)"));
                UpdateAccount();
            };
            var folderRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            folderRow.Controls.Add(new Label { AutoSize = true, Text = t("目录", "Folder"), Margin = new Padding(3, 7, 8, 0), Width = 60 });
            folderRow.Controls.Add(syncFolder);
            var changeFolder = new Button { AutoSize = true, Text = t("更改…", "Change…") };
            var openSync = new Button { AutoSize = true, Text = t("打开", "Open") };
            folderRow.Controls.Add(changeFolder);
            folderRow.Controls.Add(openSync);
            var syncNow = new Button { AutoSize = true, Text = t("立即同步", "Sync Now") };
            var syncActions = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            syncAuto.Margin = new Padding(3, 7, 16, 0);
            syncActions.Controls.Add(syncAuto);
            syncActions.Controls.Add(syncNow);
            syncAuto.CheckedChanged += delegate { if (!refreshing) Settings.SyncAuto = syncAuto.Checked; };
            changeFolder.Click += delegate
            {
                using (var dialog = new FolderBrowserDialog { SelectedPath = Settings.SyncFolder, Description = t("板子脚本和烧录包放到哪个文件夹", "Where to put board scripts and firmware") })
                {
                    if (dialog.ShowDialog(this) != DialogResult.OK) return;
                    Settings.SyncFolder = dialog.SelectedPath;
                    syncFolder.Text = Settings.SyncFolder;
                }
            };
            openSync.Click += delegate
            {
                try { Directory.CreateDirectory(Settings.SyncFolder); System.Diagnostics.Process.Start("explorer.exe", "\"" + Settings.SyncFolder + "\""); }
                catch (Exception) { }
            };
            syncNow.Click += delegate
            {
                var handler = SyncNowRequested;
                if (handler != null) handler();
            };
            var syncTop = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(4) };
            syncTop.Controls.AddRange(new Control[] {
                new Label { AutoSize = true, ForeColor = SystemColors.GrayText, MaximumSize = new Size((int)(660 * scale), 0),
                    Text = t("用和手机 App 一样的服务器地址、邮箱和密码登录后，自动从服务器下载最新的板子脚本和烧录包（.soc）到下面的目录，拿来用 Luatools 烧录。文件没变不会重下；断了会接着下。",
                             "Sign in with the same server, email and password as the phone app. The latest board scripts and firmware (.soc) are downloaded into the folder below, ready for Luatools. Unchanged files are skipped; interrupted downloads resume.") },
                serverRow, emailRow, passwordRow2, syncAccount, folderRow, syncActions });
            var syncPanel = new Panel { Dock = DockStyle.Fill };
            syncPanel.Controls.Add(syncLog);
            syncPanel.Controls.Add(syncTop);
            syncLog.BringToFront();
            syncPage.Controls.Add(syncPanel);
            // 板子页：列出这台电脑上插着的所有板子，双击切换正在桥接的那块。
            var boardsPage = new TabPage(t("板子", "Boards"));
            AddColumns(boardsList, t, new[] { t("状态", "Status"), t("型号", "Model"), t("版本", "Version"), t("线路", "Route"), t("串口", "Port") }, new[] { 120, 150, 110, 110, 200 });
            boardsList.DoubleClick += delegate
            {
                if (boardsList.SelectedItems.Count == 0) return;
                var handler = PortChosen;
                if (handler != null) handler(boardsList.SelectedItems[0].Tag as string);
            };
            var boardsTop = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(4) };
            var boardsRow = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
            var boardsRefresh = new Button { AutoSize = true, Text = t("刷新列表", "Refresh") };
            boardsRefresh.Click += delegate { var h = BoardRefreshRequested; if (h != null) h(); };
            boardsRow.Controls.Add(new Label { AutoSize = true, ForeColor = SystemColors.GrayText, Margin = new Padding(3, 7, 8, 0),
                Text = t("双击一块板就切换桥接。绿色加粗是当前正在用的那块。", "Double-click a board to switch. The bold green row is in use.") });
            boardsRow.Controls.Add(boardsRefresh);
            boardsTop.Controls.Add(boardsRow);
            boardsPage.Controls.Add(boardsList);
            boardsPage.Controls.Add(boardsTop);
            boardsList.BringToFront();
            SetBoard(null, t);
            // 日志放第一页：出问题时一打开窗口就能看到。
            tabs.TabPages.Add(logPage);
            tabs.TabPages.Add(boardsPage);
            tabs.TabPages.Add(wifiPage);
            tabs.TabPages.Add(speedPage);
            tabs.TabPages.Add(smsPage);
            tabs.TabPages.Add(callPage);
            tabs.TabPages.Add(syncPage);

            var openFolder = new Button { AutoSize = true, Text = t("打开文件夹", "Open Folder") };
            openFolder.Click += delegate
            {
                Directory.CreateDirectory(Records.Folder);
                System.Diagnostics.Process.Start("explorer.exe", "\"" + Records.Folder + "\"");
            };
            var clear = new Button { AutoSize = true, Text = t("清除记录…", "Clear Records…") };
            clear.Click += delegate
            {
                if (MessageBox.Show(this, t("删除这台电脑上的全部短信和通话记录？删除后无法恢复。", "Delete all SMS and call records on this PC? This can't be undone."),
                        AppName.Display, MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.OK) return;
                try { Records.Clear(); } catch (Exception) { }
                ReloadRecords(t);
            };
            var quit = new Button { AutoSize = true, Text = t("退出", "Quit") };
            quit.Click += delegate
            {
                var handler = QuitRequested;
                if (handler != null) handler();
            };
            var bottom = new FlowLayoutPanel { Dock = DockStyle.Bottom, AutoSize = true, FlowDirection = FlowDirection.RightToLeft, Padding = new Padding(8) };
            bottom.Controls.AddRange(new Control[] { quit, clear, openFolder });

            Controls.Add(tabs);
            Controls.Add(bottom);
            Controls.Add(top);
            tabs.BringToFront();
            FormClosing += (sender, e) =>
            {
                if (AllowClose || e.CloseReason != CloseReason.UserClosing) return;
                e.Cancel = true;
                Hide();
                var hidden = Hidden;
                if (hidden != null) hidden();
            };
            this.t = t;
            RefreshSettings();
            LoadPorts(t, null);
            ReloadRecords(t);
        }

        readonly Func<string, string, string> t;
        bool refreshing;

        void Changed()
        {
            var handler = SettingsChanged;
            if (handler != null) handler();
        }

        static void AddColumns(ListView list, Func<string, string, string> t, string[] titles, int[] widths)
        {
            float scale;
            using (var graphics = list.CreateGraphics()) scale = graphics.DpiX / 96F;
            for (int i = 0; i < titles.Length; i++) list.Columns.Add(titles[i], (int)(widths[i] * scale));
        }

        public void RefreshSettings()
        {
            refreshing = true;
            login.Checked = Settings.OpenAtLogin;
            awake.Checked = Settings.KeepAwake;
            record.Checked = Settings.RecordLogs;
            bridgeBox.Checked = Settings.BridgeEnabled;
            syncAuto.Checked = Settings.SyncAuto;
            syncFolder.Text = Settings.SyncFolder;
            if (!syncServer.Focused && syncServer.Text == "") syncServer.Text = Settings.Server ?? ScriptSync.DefaultServer;
            if (!syncEmail.Focused && syncEmail.Text == "") syncEmail.Text = Settings.Email ?? "";
            UpdateAccount();
            refreshing = false;
        }

        /// 账号区：登录了就显示账号、锁住输入框；没登录可以填（还在用老同步码的会提示）。
        void UpdateAccount()
        {
            bool logged = Settings.Token != null;
            if (!syncLoggingIn)
            {
                if (logged) { syncAccount.Text = t("● 已登录：", "● Signed in: ") + Settings.Email + "（" + Settings.Server + "）"; syncAccount.ForeColor = Color.SeaGreen; }
                else if (ScriptSync.ValidKey(Settings.SyncKey)) { syncAccount.Text = t("○ 还没登录：现在用旧的同步码下载；登录后改用账号", "○ Not signed in: using the old sync code for now"); syncAccount.ForeColor = Color.DarkOrange; }
                else { syncAccount.Text = t("○ 还没登录", "○ Not signed in"); syncAccount.ForeColor = Color.DarkOrange; }
            }
            syncServer.Enabled = syncEmail.Enabled = syncPassword.Enabled = !logged && !syncLoggingIn;
            syncLogin.Enabled = !logged && !syncLoggingIn;
            syncLogout.Enabled = logged && !syncLoggingIn;
        }

        public void AppendSyncLog(string line)
        {
            if (syncLog.TextLength > 60000) syncLog.Clear();
            syncLog.AppendText(line + Environment.NewLine);
        }

        /// 桥接提示：上网顺序、连着 Wi‑Fi 时建议关桥接。warn = 用橙色（要用户注意）。
        public void SetBridgeHint(string text, bool warn)
        {
            bridgeHint.Text = text ?? "";
            bridgeHint.Visible = !string.IsNullOrEmpty(text);
            bridgeHint.ForeColor = warn ? Color.DarkOrange : Color.SteelBlue;
        }

        // 板子信息：null = 没连着；hasWifi null = 老脚本没报（780 老脚本没有 Wi‑Fi，按没有算）。
        bool? boardWifi;
        public void SetBoard(string text, Func<string, string, string> t, bool? hasWifi = null)
        {
            board.Text = text ?? "";
            board.Visible = text != null;
            boardWifi = text == null ? (bool?)null : (hasWifi ?? false);
            if (text == null) wifiNote.Text = t("板子没连上。用 USB 插好板子、窗口上方显示已连接后再配 Wi‑Fi。", "The board isn't connected. Plug it in by USB and wait until it shows Connected.");
            else if (boardWifi == false) wifiNote.Text = t("这块板子没有 Wi‑Fi 功能，只能用桥接或 4G 上网。", "This board has no Wi‑Fi. It can only use this PC (bridge) or 4G.");
            else wifiNote.Text = t("扫描后点一个 Wi‑Fi，或直接输入名称。", "Scan and pick a network, or type its name.");
            if (text == null || boardWifi == false) wifiBusy = false;
            UpdateWifiControls();
        }

        /// 刷新「板子」页列表。rows 是后台线程探好的快照，这里只在界面线程重建，不并发修改。
        public void SetBoards(List<BoardEntry> rows, string connected)
        {
            boardsList.BeginUpdate();
            boardsList.Items.Clear();
            foreach (var row in rows)
            {
                var item = new ListViewItem(row.Status);
                item.Tag = row.Port;
                item.SubItems.Add(row.Model);
                item.SubItems.Add(row.Version);
                item.SubItems.Add(row.Net);
                item.SubItems.Add(row.PortLabel);
                if (row.Connected)
                {
                    item.Font = new Font(boardsList.Font, FontStyle.Bold);
                    item.BackColor = Color.FromArgb(220, 245, 220);
                }
                else if (row.Active)
                {
                    item.Font = new Font(boardsList.Font, FontStyle.Bold);
                }
                boardsList.Items.Add(item);
            }
            boardsList.EndUpdate();
        }

        void UpdateWifiControls()
        {
            bool usable = boardWifi == true;
            wifiScan.Enabled = usable && !wifiBusy;
            wifiConnect.Enabled = usable && !wifiBusy;
            wifiList.Enabled = usable;
            wifiName.Enabled = usable;
            wifiPassword.Enabled = usable && !wifiOpen.Checked;
            wifiOpen.Enabled = usable;
            if (!usable) wifiState.Text = "";
        }

        /// 板子回的配网消息：scan 列表、wifi 试连状态、error。
        public void ShowSetupReply(Dictionary<string, object> reply)
        {
            object kind;
            reply.TryGetValue("t", out kind);
            if ((kind as string) == "scan")
            {
                wifiBusy = false;
                wifiList.BeginUpdate();
                wifiList.Items.Clear();
                object list;
                if (reply.TryGetValue("list", out list) && list is System.Collections.ArrayList)
                {
                    foreach (var entry in (System.Collections.ArrayList)list)
                    {
                        var item = entry as Dictionary<string, object>;
                        if (item == null || !(item.ContainsKey("ssid"))) continue;
                        string ssid = Convert.ToString(item["ssid"]);
                        string rssi = item.ContainsKey("rssi") && item["rssi"] != null ? item["rssi"] + " dBm" : "";
                        int channel = item.ContainsKey("ch") && item["ch"] != null ? Convert.ToInt32(item["ch"]) : 0;
                        string band = channel == 0 ? "" : channel <= 14 ? "2.4 GHz" : t("5 GHz（连不了）", "5 GHz (not supported)");
                        wifiList.Items.Add(new ListViewItem(new[] { ssid, rssi, band }) { Tag = ssid });
                    }
                }
                wifiList.EndUpdate();
                wifiState.Text = wifiList.Items.Count == 0 ? t("没扫到 Wi‑Fi，可以直接输入名称。", "No networks found. You can type the name.")
                                                           : t("扫到 ", "Found ") + wifiList.Items.Count + t(" 个", " networks");
            }
            else if ((kind as string) == "wifi")
            {
                object stateValue;
                reply.TryGetValue("state", out stateValue);
                string state = stateValue as string;
                if (state == "trying") { wifiState.Text = t("板子正在试连…", "The board is trying…"); }
                else
                {
                    wifiBusy = false;
                    if (state == "ok") { wifiState.Text = t("连上了，已保存。板子会按上网方式设置自动用 Wi‑Fi。", "Connected and saved. The board will use Wi‑Fi per its network settings."); wifiPassword.Clear(); }
                    else if (state == "busy") wifiState.Text = t("板子正在通话，挂断后再试。", "The board is on a call. Try again after it ends.");
                    else if (state == "invalid") wifiState.Text = t("名称或密码格式不对。", "Name or password format is wrong.");
                    else wifiState.Text = t("连不上这个 Wi‑Fi：检查密码，或换 2.4 GHz、WPA2 的网络。原来的网络不受影响。", "Couldn't connect. Check the password, or use 2.4 GHz WPA2. Nothing else changed.");
                }
            }
            else if ((kind as string) == "error")
            {
                wifiBusy = false;
                wifiState.Text = t("这块板子没有 Wi‑Fi 功能。", "This board has no Wi‑Fi.");
            }
            UpdateWifiControls();
        }

        public void ShowStatus(string text, string trafficText)
        {
            status.Text = text;
            traffic.Text = trafficText ?? "";
            traffic.Visible = trafficText != null;
        }

        string connected;
        public void SetConnectedPort(string port)
        {
            if (port == connected) return;   // 板子每 2 秒回一次 ready，串口没变就不重新列（列串口要查 WMI，慢）
            connected = port;
            if (!ports.DroppedDown) LoadPorts(t, null);
        }

        /// 每次展开都重新列出串口，这样新插的设备马上能选。
        void LoadPorts(Func<string, string, string> t, object unused)
        {
            string selected = Settings.SelectedPort;
            ports.Items.Clear();
            ports.Items.Add(new PortChoice { Port = null, Title = t("自动识别（推荐）", "Automatic (Recommended)") });
            int index = 0;
            foreach (var device in Devices.List())
            {
                string title = (device.Name == "" ? "" : device.Name + "  ") + device.Port;
                if (device.Port == connected) title += t("（正在使用）", " (In Use)");
                ports.Items.Add(new PortChoice { Port = device.Port, Title = title });
                if (device.Port == selected) index = ports.Items.Count - 1;
            }
            if (selected != null && index == 0)
            {
                ports.Items.Add(new PortChoice { Port = selected, Title = selected + t("（未插入）", " (Not Connected)") });
                index = ports.Items.Count - 1;
            }
            ports.SelectedIndex = index;
        }

        public void ReloadRecords() { ReloadRecords(t); }

        public void SetLog(IEnumerable<string> lines)
        {
            logBox.Text = string.Join("\r\n", lines) + "\r\n";
            logBox.SelectionStart = logBox.TextLength;
            logBox.ScrollToCaret();
        }

        public void AppendLog(string line) { logBox.AppendText(line + "\r\n"); }

        void ReloadRecords(Func<string, string, string> t)
        {
            Fill(smsList, Records.Read(Records.SmsPath), row => row);
            Fill(callList, Records.Read(Records.CallsPath), row =>
            {
                int seconds;
                if (row.Length > 3 && int.TryParse(row[3], out seconds))
                    row[3] = seconds >= 3600 ? (seconds / 3600) + ":" + (seconds / 60 % 60).ToString("00") + ":" + (seconds % 60).ToString("00")
                                             : (seconds / 60) + ":" + (seconds % 60).ToString("00");
                return row;
            });
        }

        static void Fill(ListView list, List<string[]> rows, Func<string[], string[]> format)
        {
            list.BeginUpdate();
            list.Items.Clear();
            foreach (var row in rows)
            {
                var cells = format(row).Select(c => c.Replace('\n', ' ')).ToArray();
                list.Items.Add(new ListViewItem(cells));
            }
            list.EndUpdate();
        }
    }

    // 用户设置放在注册表当前用户下，不需要管理员权限。
    /// 从服务器同步板子脚本和烧录包（.soc）：和原来的 PowerShell 同步终端（tools/winsync）同一个私密目录、同一份清单。
    /// 清单 manifest.txt 每行「sha256  相对路径」，第一行「# v 版本」。按 SHA256 比较，变了才下载；先下到 .part，校验通过才替换。
    /// 只写存放目录里清单列出的文件，不上传任何东西；同步完发一次心跳（主控 nginx 日志里能看到这台电脑在线）。
    class ScriptSync
    {
        // 主控地址：登录时填的服务器地址；没登录（老的同步码方式）时读环境变量 SIMVOICE_SITE 或 exe 同目录的 site.txt。
        static string LegacySite
        {
            get
            {
                if (site == null)
                {
                    string value = Environment.GetEnvironmentVariable("SIMVOICE_SITE");
                    if (string.IsNullOrEmpty(value))
                    {
                        try
                        {
                            string file = Path.Combine(Path.GetDirectoryName(Application.ExecutablePath), "site.txt");
                            if (File.Exists(file)) value = File.ReadAllText(file).Trim();
                        }
                        catch { }
                    }
                    site = string.IsNullOrEmpty(value) ? "https://user.example.test" : value.TrimEnd(new[] { '/' });
                }
                return site;
            }
        }
        static string site;
        public const string DefaultServer = "https://user.simvoice.top";
        static readonly System.Text.RegularExpressions.Regex KeyPattern = new System.Text.RegularExpressions.Regex("^[0-9a-f]{32}$");
        public event Action<string> Line;
        int running;
        string lastVersion = "";
        bool lastViaMirror;

        public static bool ValidKey(string key) { return key != null && KeyPattern.IsMatch(key); }

        /// 这台电脑装过 PowerShell 同步终端的话，从它的脚本里读出同步码，不用再手动填。
        public static string FindKey(out string folderFound)
        {
            folderFound = null;
            var places = new[] {
                Path.GetDirectoryName(Application.ExecutablePath),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "Voice") };
            foreach (string folder in places)
            {
                try
                {
                    string file = Path.Combine(folder, "xd_sync.ps1");
                    if (!File.Exists(file)) continue;
                    var match = System.Text.RegularExpressions.Regex.Match(File.ReadAllText(file), @"\$Key\s*=\s*'([0-9a-f]{32})'");
                    if (match.Success) { folderFound = folder; return match.Groups[1].Value; }
                }
                catch (Exception) { }
            }
            return null;
        }

        void Say(string text)
        {
            var handler = Line;
            if (handler != null) handler(DateTime.Now.ToString("HH:mm:ss") + "  " + text);
        }

        // ------------------------------------------------------------ 账号（和手机 App 一样：服务器地址 + 邮箱 + 密码）

        /// 规范服务器地址：补 https://、去掉结尾 /；只收 https（登录 token 不能明文传）。出错返回 null。
        public static string NormalizeServer(string text)
        {
            text = (text ?? "").Trim();
            if (text == "") text = DefaultServer;
            if (!text.Contains("://")) text = "https://" + text;
            Uri uri;
            if (!Uri.TryCreate(text, UriKind.Absolute, out uri) || uri.Scheme != "https" || uri.Host == "") return null;
            return ("https://" + uri.Authority + uri.AbsolutePath).TrimEnd(new[] { '/' });
        }

        static string ReadError(WebException error)
        {
            try
            {
                var response = error.Response as HttpWebResponse;
                if (response == null) return "连不上服务器（" + error.Status + "）";
                using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                {
                    var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                    object message;
                    if (data != null && data.TryGetValue("error", out message) && message is string) return (string)message;
                }
                return "服务器返回 HTTP " + (int)response.StatusCode;
            }
            catch (Exception) { return "连不上服务器"; }
        }

        /// source 决定走哪条路：主站（系统证书）或中转（只认中转根证书），token 也从它带。
        static string PostJson(Source source, string url, Dictionary<string, string> body, int timeoutMs)
        {
            var request = Open(source, url);
            request.Method = "POST";
            request.ContentType = "application/json";
            request.Timeout = timeoutMs;
            request.ReadWriteTimeout = timeoutMs;
            byte[] raw = Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(body));
            using (var stream = request.GetRequestStream()) stream.Write(raw, 0, raw.Length);
            using (var response = (HttpWebResponse)request.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                return reader.ReadToEnd();
        }

        /// 登录：成功返回 null 并保存（token 用 Windows 加密存在注册表，密码不保存）；失败返回提示。
        public static string Login(string server, string email, string password)
        {
            server = NormalizeServer(server);
            if (server == null) return "服务器地址不对（要 https://）";
            email = (email ?? "").Trim();
            if (email == "" || string.IsNullOrEmpty(password)) return "请填写邮箱和密码";
            try
            {
                var body = new Dictionary<string, string> { { "email", email }, { "password", password } };
                string text;
                try { text = PostJson(new Source(), server + "/v1/auth/login", body, 15000); }
                catch (WebException error)
                {
                    // 主站回了话（密码错、限流）就照实说；连不上（夜里国际线路断）才改走中转。
                    if (error.Response != null) return ReadError(error);
                    var mirror = MirrorSource(server, null);
                    if (mirror == null) return ReadError(error);
                    try { text = PostJson(mirror, mirror.Base + "/v1/auth/login", body, 30000); }
                    catch (WebException second)
                    {
                        if (second.Response != null) return ReadError(second);
                        return "主站和中转都连不上（" + error.Status + " / " + second.Status + "）";
                    }
                }
                var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text);
                object token;
                if (data == null || !data.TryGetValue("token", out token) || !(token is string) || ((string)token).Length == 0) return "服务器回复看不懂";
                object shown;
                Settings.SaveAccount(server, data.TryGetValue("email", out shown) && shown is string ? (string)shown : email, (string)token);
                return null;
            }
            catch (WebException error) { return ReadError(error); }
            catch (Exception error) { return "登录出错：" + error.GetType().Name; }
        }

        public static void Logout()
        {
            string server = Settings.Server, token = Settings.Token;
            Settings.ClearAccount();
            if (server == null || token == null) return;
            ThreadPool.QueueUserWorkItem(delegate
            {
                try { PostJson(new Source { Token = token }, server + "/v1/auth/logout", new Dictionary<string, string>(), 30000); } catch (Exception) { }
            });
        }

        static string AppVersion { get { return Assembly.GetExecutingAssembly().GetName().Version.ToString(3); } }

        // ------------------------------------------------------------ 下载

        /// 一个下载来源：主站（正规证书）或中转（私有证书，只认主控告诉我们的那张根证书）。
        class Source
        {
            public string Manifest, Files, Token, Base;
            public byte[] PinnedRoot;   // null = 用系统证书
            public string Label;
        }

        /// 这个服务器的中转入口：先用主站清单里给过的（这个账号自己的中转机），
        /// 没有（第一次登录时主站就连不上）再用编译时内置的那个——只在登录的就是内置的那台主站时用。
        static Source MirrorSource(string server, string token)
        {
            string url = null, ca = null;
            if (Settings.Server == server && !string.IsNullOrEmpty(Settings.MirrorUrl) && !string.IsNullOrEmpty(Settings.MirrorCa))
            { url = Settings.MirrorUrl; ca = Settings.MirrorCa; }
            else if (BuiltinMirror.Url != "" && BuiltinMirror.Ca != "" && server == BuiltinMirror.Server)
            { url = BuiltinMirror.Url; ca = BuiltinMirror.Ca; }
            if (url == null) return null;
            try
            {
                return new Source { Base = url, Manifest = url + "/v1/downloads/manifest", Files = url + "/v1/downloads/files/", Token = token,
                                    PinnedRoot = Convert.FromBase64String(ca), Label = "中转" };
            }
            catch (FormatException) { return null; }
        }

        static HttpWebRequest Open(Source source, string url)
        {
            ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072;   // TLS 1.2（.NET 4 默认不开，服务器只认 1.2+）
            var request = (HttpWebRequest)WebRequest.Create(url);
            request.Timeout = 30000;            // 连上并收到响应头
            request.ReadWriteTimeout = 60000;   // 每次读：60 秒一个字节都没有才算卡死（大文件不限总时长）
            request.UserAgent = "XVoiceHelper/" + AppVersion;
            request.AutomaticDecompression = DecompressionMethods.None;
            if (!string.IsNullOrEmpty(source.Token)) request.Headers["Authorization"] = "Bearer " + source.Token;
            if (source.PinnedRoot != null)
            {
                byte[] pinned = source.PinnedRoot;
                request.ServerCertificateValidationCallback = (sender, certificate, chain, errors) =>
                {
                    if (certificate == null) return false;
                    try
                    {
                        var root = new System.Security.Cryptography.X509Certificates.X509Certificate2(pinned);
                        var built = new System.Security.Cryptography.X509Certificates.X509Chain();
                        built.ChainPolicy.RevocationMode = System.Security.Cryptography.X509Certificates.X509RevocationMode.NoCheck;
                        built.ChainPolicy.VerificationFlags = System.Security.Cryptography.X509Certificates.X509VerificationFlags.AllowUnknownCertificateAuthority;
                        built.ChainPolicy.ExtraStore.Add(root);
                        if (!built.Build(new System.Security.Cryptography.X509Certificates.X509Certificate2(certificate))) return false;
                        var top = built.ChainElements[built.ChainElements.Count - 1].Certificate;
                        return top.Thumbprint == root.Thumbprint;   // 证书链必须到主控给的那张根证书（不比对名字：证书写的是中转机 IP）
                    }
                    catch (Exception) { return false; }
                };
            }
            return request;
        }

        static byte[] Fetch(Source source, string url, int attempts)
        {
            for (int attempt = 1; attempt <= attempts; attempt++)
            {
                try
                {
                    using (var response = (HttpWebResponse)Open(source, url).GetResponse())
                    using (var stream = response.GetResponseStream())
                    using (var memory = new MemoryStream())
                    {
                        stream.CopyTo(memory);
                        return memory.ToArray();
                    }
                }
                catch (WebException error)
                {
                    var response = error.Response as HttpWebResponse;
                    if (response != null && (response.StatusCode == HttpStatusCode.Unauthorized || response.StatusCode == HttpStatusCode.Forbidden))
                        throw new UnauthorizedAccessException(ReadError(error));
                    if (attempt < attempts) Thread.Sleep(2000);
                }
                catch (Exception) { if (attempt < attempts) Thread.Sleep(2000); }
            }
            return null;
        }

        /// 下载到 part 文件，断了接着下（Range）；下完核对 sha256。成功返回 true。
        bool Download(Source source, string url, string part, string hash, string name)
        {
            try { if (File.Exists(part) && ShaFile(part) == hash) return true; } catch (Exception) { }
            long lastReport = 0;
            for (int attempt = 1; attempt <= 8; attempt++)
            {
                try
                {
                    Directory.CreateDirectory(Path.GetDirectoryName(part));
                    long have = File.Exists(part) ? new FileInfo(part).Length : 0;
                    var request = Open(source, url);
                    if (have > 0) request.AddRange(have);
                    HttpWebResponse response;
                    try { response = (HttpWebResponse)request.GetResponse(); }
                    catch (WebException error)
                    {
                        var failed = error.Response as HttpWebResponse;
                        if (failed != null && (int)failed.StatusCode == 416) { File.Delete(part); failed.Close(); continue; }   // 服务器上文件变短了：重下
                        throw;
                    }
                    using (response)
                    {
                        bool resume = response.StatusCode == HttpStatusCode.PartialContent;
                        if (have > 0 && resume) Say("接着下 " + name + "（已有 " + (have / 1024) + " KB）");
                        long total = response.ContentLength >= 0 ? response.ContentLength + (resume ? have : 0) : -1;
                        using (var input = response.GetResponseStream())
                        using (var output = new FileStream(part, resume ? FileMode.Append : FileMode.Create, FileAccess.Write))
                        {
                            byte[] buffer = new byte[65536];
                            int read;
                            while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                output.Write(buffer, 0, read);
                                long now = output.Length;
                                if (total > 2 << 20 && now - lastReport >= 2 << 20) { lastReport = now; Say(string.Format("{0}：{1:0.0}/{2:0.0} MB", name, now / 1048576.0, total / 1048576.0)); }
                            }
                        }
                    }
                    if (ShaFile(part) == hash) return true;
                    File.Delete(part);   // 内容不对（服务器上换了新版？）：整个重下
                    Say("校验不对，重下 " + name);
                }
                catch (UnauthorizedAccessException) { throw; }
                catch (WebException error)
                {
                    var response = error.Response as HttpWebResponse;
                    if (response != null && (response.StatusCode == HttpStatusCode.Unauthorized || response.StatusCode == HttpStatusCode.Forbidden))
                        throw new UnauthorizedAccessException(ReadError(error));
                }
                catch (IOException) { }
                catch (Exception) { }
                if (attempt < 8) Thread.Sleep(Math.Min(30, 2 * attempt) * 1000);
            }
            return false;
        }

        static string ShaFile(string path)
        {
            using (var sha = System.Security.Cryptography.SHA256.Create())
            using (var stream = File.OpenRead(path))
                return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }

        /// 能同步吗：登录了，或者还在用老的同步码。
        public static bool Ready { get { return Settings.Token != null || ValidKey(Settings.SyncKey); } }

        /// 后台同步一次；上一次还没完就跳过。quiet = 自动同步时没变化不写日志。
        public void Start(string folder, bool quiet)
        {
            if (!Ready || string.IsNullOrEmpty(folder)) { if (!quiet) Say("请先在上面用账号登录"); return; }
            if (Interlocked.CompareExchange(ref running, 1, 0) != 0) return;
            ThreadPool.QueueUserWorkItem(delegate
            {
                try { Run(folder, quiet); }
                catch (UnauthorizedAccessException error)
                {
                    Say("登录已失效（" + error.Message + "），请重新登录");
                    if (Settings.Token != null) Settings.ClearAccount();
                }
                catch (Exception error) { Say("同步出错：" + error.GetType().Name); }
                finally { Interlocked.Exchange(ref running, 0); }
            });
        }

        void Run(string folder, bool quiet)
        {
            string token = Settings.Token, key = Settings.SyncKey;
            var sources = new List<Source>();
            if (token != null)
            {
                string server = Settings.Server;
                sources.Add(new Source { Manifest = server + "/v1/downloads/manifest", Files = server + "/v1/downloads/files/", Token = token, Label = "主站" });
                // 主站连不上时（夜里国际线路常断）走中转机：上次主站清单给的，没有就用内置的。
                var mirror = MirrorSource(server, token);
                if (mirror != null) sources.Add(mirror);
            }
            else
            {
                string root = LegacySite + "/dl/" + key;
                sources.Add(new Source { Manifest = root + "/manifest.txt", Files = root + "/files/", Label = "主站" });
            }

            byte[] manifest = null;
            Source source = null;
            foreach (var candidate in sources)
            {
                manifest = Fetch(candidate, candidate.Manifest + "?t=" + DateTime.UtcNow.Ticks, 2);
                if (manifest != null) { source = candidate; break; }
            }
            string status, version = "";
            if (manifest == null)
            {
                status = "neterr";
                Say("连不上服务器，稍后再试");
            }
            else
            {
                bool viaMirror = source.PinnedRoot != null;
                if (viaMirror != lastViaMirror) { Say(viaMirror ? "主站连不上，改走中转下载" : "主站恢复，改回主站下载"); lastViaMirror = viaMirror; }
                int updated = 0, bad = 0, total = 0;
                // 两步走：先把所有变了的文件下载到 .part 并校验（断了下次接着下）；全部成功才一起替换。
                // 有一个没下好就一个都不换，目录里始终是上一套完整版本（不会烧到新旧混合的脚本）。
                var changed = new List<string>();
                var names = new List<string>();
                string mirrorUrl = null, mirrorCa = null;
                foreach (string raw in Encoding.UTF8.GetString(manifest).Split(new[] { '\n' }))
                {
                    string line = raw.Trim().TrimStart(new[] { '﻿' });
                    if (line.Length == 0) continue;
                    if (line.StartsWith("# v ")) { version = line.Substring(4).Trim(); continue; }
                    if (line.StartsWith("# mirror-ca ")) { mirrorCa = line.Substring(12).Trim(); continue; }
                    if (line.StartsWith("# mirror ")) { mirrorUrl = line.Substring(9).Trim().TrimEnd(new[] { '/' }); continue; }
                    if (line.StartsWith("#")) continue;
                    string[] parts = line.Split(new[] { ' ', '\t' }, 2, StringSplitOptions.RemoveEmptyEntries);
                    if (parts.Length != 2) continue;
                    string hash = parts[0].ToLowerInvariant(), relative = parts[1].Trim();
                    if (relative.Contains("..") || relative.StartsWith("/") || relative.Contains(":") || relative.Contains("\\")) continue;
                    total++;
                    string target = Path.Combine(folder, relative.Replace('/', '\\'));
                    try { if (File.Exists(target) && ShaFile(target) == hash) continue; }
                    catch (Exception) { }
                    string url = source.Files + string.Join("/", relative.Split(new[] { '/' }).Select(Uri.EscapeDataString));
                    if (!Download(source, url, target + ".part", hash, relative)) { bad++; Say("没下好：" + relative + "（下次接着下）"); continue; }
                    changed.Add(target);
                    names.Add(relative);
                }
                // 只有主站（正规证书）给的备用地址才记下来
                if (token != null && !viaMirror && mirrorUrl != null && mirrorUrl.StartsWith("https://")) { Settings.MirrorUrl = mirrorUrl; Settings.MirrorCa = mirrorCa; }
                if (bad > 0 && changed.Count > 0) Say("有文件没下好，这次先不替换（目录里还是上一套完整版本），下好的部分留着，下次接着下");
                if (bad == 0 && changed.Count > 0)
                {
                    // 新文件都已在 .part 里；逐个把旧文件改名成 .bak、新文件放进去。
                    // 中途出错就把已放进去的撤掉、.bak 改回来：目录要么是整套新版，要么还是整套旧版。
                    var placed = new List<int>();
                    bool ok = true;
                    try
                    {
                        for (int i = 0; i < changed.Count; i++)
                        {
                            string target = changed[i], backup = target + ".bak";
                            if (File.Exists(backup)) File.Delete(backup);
                            // 正在运行的 exe 不能删但能改名，所以统一用改名
                            if (File.Exists(target)) File.Move(target, backup);
                            placed.Add(i);
                            File.Move(target + ".part", target);
                        }
                    }
                    catch (Exception)
                    {
                        ok = false;
                    }
                    if (ok)
                    {
                        for (int i = 0; i < changed.Count; i++)
                        {
                            updated++;
                            Say("已更新 " + names[i]);
                            // 旧文件：删得掉就删；正在运行的 exe 删不掉，留着 .bak，下次同步再删
                            try { File.Delete(changed[i] + ".bak"); } catch (Exception) { }
                        }
                    }
                    else
                    {
                        bad = changed.Count;
                        var stuck = new List<string>();
                        foreach (int i in placed)
                        {
                            string target = changed[i], backup = target + ".bak";
                            try
                            {
                                if (File.Exists(backup)) { if (File.Exists(target)) File.Delete(target); File.Move(backup, target); }
                                else if (File.Exists(target)) File.Delete(target);   // 原来没有这个文件：撤掉新放的
                            }
                            catch (Exception) { stuck.Add(names[i]); }
                        }
                        if (stuck.Count == 0)
                            Say("写不进去（文件被占用或磁盘满？），已恢复成上一套完整版本，稍后重试");
                        else
                            Say("写不进去，而且这些文件没能恢复（旧版留在同名 .bak）：" + string.Join("、", stuck)
                                + "。这个目录现在新旧混合，先别拿去烧录，关掉占用文件的程序后点「立即同步」");
                    }
                }
                status = bad > 0 ? "retry-" + bad : updated > 0 ? "updated-" + updated : "ok";
                if (!quiet || updated > 0 || bad > 0 || version != lastVersion)
                    Say(bad > 0 ? "还有 " + bad + " 个没同步好" : total == 0 ? "服务器上还没有可下载的文件" : "已是最新：" + (version == "" ? total + " 个文件" : version) + "（" + folder + "）");
                if (bad == 0) lastVersion = version;
            }
            if (token == null)
                Fetch(sources[0], LegacySite + "/v1/winsync-hb/" + key + "?s=" + status + "&v=" + Uri.EscapeDataString(version)
                      + "&pc=" + Uri.EscapeDataString(Environment.MachineName) + "&app=helper", 1);
        }
    }

    static class Settings
    {
        const string KeyPath = @"Software\SimVoiceBridge";
        const string RunPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string RunName = "XVoiceHelper";
        const string OldRunName = "SimVoiceBridge";

        static object Read(string name, object fallback)
        {
            using (var key = Registry.CurrentUser.OpenSubKey(KeyPath))
            {
                return key == null ? fallback : key.GetValue(name, fallback);
            }
        }

        static void Write(string name, object value)
        {
            using (var key = Registry.CurrentUser.CreateSubKey(KeyPath))
            {
                if (value == null) key.DeleteValue(name, false);
                else key.SetValue(name, value);
            }
        }

        public static string SelectedPort
        {
            get { return Read("SelectedPort", null) as string; }
            set { Write("SelectedPort", value); }
        }

        public static bool KeepAwake
        {
            get { return (int)Read("KeepAwake", 1) != 0; }
            set { Write("KeepAwake", value ? 1 : 0); }
        }

        /// 默认不记录：短信内容属于隐私，要用户自己打开。
        public static bool RecordLogs
        {
            get { return (int)Read("RecordLogs", 0) != 0; }
            set { Write("RecordLogs", value ? 1 : 0); }
        }

        /// 桥接上网开关（默认开）。关掉后板子不走这台电脑，串口日志、配 Wi‑Fi 照常。
        public static bool BridgeEnabled
        {
            get { return (int)Read("BridgeEnabled", 1) != 0; }
            set { Write("BridgeEnabled", value ? 1 : 0); }
        }

        /// 脚本同步：同步码（服务器上私密目录名）、存放目录（默认和本程序同一个文件夹）、是否每 15 秒自动同步。
        public static string SyncKey
        {
            get { return Read("SyncKey", null) as string; }
            set { Write("SyncKey", string.IsNullOrEmpty(value) ? null : value); }
        }

        /// 账号登录（辅助工具下载用）：服务器地址、邮箱、登录 token（Windows DPAPI 按当前用户加密后存注册表；密码不保存）。
        public static string Server { get { return Read("Server", null) as string; } }
        public static string Email { get { return Read("Email", null) as string; } }
        public static string Token
        {
            get
            {
                var sealedToken = Read("TokenSealed", null) as byte[];
                if (sealedToken == null) return null;
                try
                {
                    return Encoding.UTF8.GetString(System.Security.Cryptography.ProtectedData.Unprotect(sealedToken, null,
                        System.Security.Cryptography.DataProtectionScope.CurrentUser));
                }
                catch (Exception) { return null; }
            }
        }

        public static void SaveAccount(string server, string email, string token)
        {
            Write("Server", server);
            Write("Email", email);
            Write("TokenSealed", System.Security.Cryptography.ProtectedData.Protect(Encoding.UTF8.GetBytes(token), null,
                System.Security.Cryptography.DataProtectionScope.CurrentUser));
            Write("MirrorUrl", null);
            Write("MirrorCa", null);
        }

        public static void ClearAccount()
        {
            Write("TokenSealed", null);
            Write("MirrorUrl", null);
            Write("MirrorCa", null);
        }

        /// 主站连不上时的备用下载地址（这个账号的中转机）和它的根证书（base64），都是主站清单里给的。
        public static string MirrorUrl { get { return Read("MirrorUrl", null) as string; } set { Write("MirrorUrl", string.IsNullOrEmpty(value) ? null : value); } }
        public static string MirrorCa { get { return Read("MirrorCa", null) as string; } set { Write("MirrorCa", string.IsNullOrEmpty(value) ? null : value); } }

        public static string SyncFolder
        {
            get
            {
                string value = Read("SyncFolder", null) as string;
                return string.IsNullOrEmpty(value) ? Path.GetDirectoryName(Application.ExecutablePath) : value;
            }
            set { Write("SyncFolder", value); }
        }

        public static bool SyncFolderIsDefault { get { return string.IsNullOrEmpty(Read("SyncFolder", null) as string); } }

        public static bool SyncAuto
        {
            get { return (int)Read("SyncAuto", 1) != 0; }
            set { Write("SyncAuto", value ? 1 : 0); }
        }

        /// 第一次打开时设为登录启动，之后尊重用户在菜单里的选择。
        public static void ConfigureLoginOnce()
        {
            if ((int)Read("LoginConfigured", 0) != 0) return;
            Write("LoginConfigured", 1);
            OpenAtLogin = true;
        }

        public static bool OpenAtLogin
        {
            get
            {
                using (var key = Registry.CurrentUser.OpenSubKey(RunPath))
                {
                    return key != null && (key.GetValue(RunName) != null || key.GetValue(OldRunName) != null);
                }
            }
            set
            {
                // 开机自启只留新名字这一项，旧版留下的 SimVoiceBridge 一律删掉，免得开机启动两份（或启动旧 exe）。
                using (var key = Registry.CurrentUser.CreateSubKey(RunPath))
                {
                    key.DeleteValue(OldRunName, false);
                    if (value) key.SetValue(RunName, "\"" + Application.ExecutablePath + "\"");
                    else key.DeleteValue(RunName, false);
                }
            }
        }
    }

    class TrayApp : ApplicationContext
    {
        [DllImport("kernel32.dll")]
        static extern uint SetThreadExecutionState(uint flags);
        const uint EsContinuous = 0x80000000, EsSystemRequired = 0x00000001;

        static readonly bool Chinese = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "zh";
        static string T(string chinese, string english) { return Chinese ? chinese : english; }

        readonly NotifyIcon icon = new NotifyIcon();
        readonly ToolStripMenuItem statusItem = new ToolStripMenuItem();
        readonly ToolStripMenuItem trafficItem = new ToolStripMenuItem();
        readonly ToolStripMenuItem portItem = new ToolStripMenuItem(T("串口", "Serial Port"));
        readonly ToolStripMenuItem loginItem = new ToolStripMenuItem(T("登录时启动", "Open at Login"));
        readonly ToolStripMenuItem awakeItem = new ToolStripMenuItem(T("连接时防止电脑休眠", "Keep PC Awake While Connected"));
        readonly ToolStripMenuItem recordItem = new ToolStripMenuItem(T("桥接时记录短信和通话", "Record SMS and Calls While Bridging"));
        readonly ToolStripMenuItem bridgeItem = new ToolStripMenuItem(T("桥接上网", "Bridge (Share This PC's Network)"));
        readonly ScriptSync sync = new ScriptSync();
        readonly List<string> syncLines = new List<string>();
        readonly System.Windows.Forms.Timer syncTimer = new System.Windows.Forms.Timer();
        MainWindow window;
        bool boardOnCellular;
        // 日志只放在内存里，不写文件。
        const int MaxLogLines = 2000;
        readonly List<string> logLines = new List<string>();
        readonly EventWaitHandle showSignal;
        readonly Engine engine;
        readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
        readonly System.Windows.Forms.Timer showTimer = new System.Windows.Forms.Timer();
        Problem? lastProblem;
        string lastLogged;
        readonly Form invoker = new Form();
        readonly EventWaitHandle stopSignal;
        string connectedPort;
        // 板子列表后台扫描：窗口可见时每 12 秒探一次其余串口，连接变化或点刷新会提前唤醒。
        Thread boardScanThread;
        volatile bool boardScanStop, boardScanNow, windowVisible;

        public TrayApp(EventWaitHandle stopSignal, EventWaitHandle showSignal)
        {
            this.stopSignal = stopSignal;
            this.showSignal = showSignal;
            var handle = invoker.Handle;   // 创建窗口句柄，后台线程才能切回界面线程
            Settings.ConfigureLoginOnce();
            statusItem.Enabled = false;
            statusItem.Text = T("正在查找板子…", "Looking for the board…");
            trafficItem.Enabled = false;
            trafficItem.Visible = false;
            portItem.DropDownOpening += delegate { BuildPortMenu(); };
            portItem.DropDownItems.Add(T("自动识别（推荐）", "Automatic (Recommended)"));
            loginItem.Click += delegate { Settings.OpenAtLogin = !Settings.OpenAtLogin; RefreshChecks(); };
            awakeItem.Click += delegate { Settings.KeepAwake = !Settings.KeepAwake; RefreshChecks(); UpdateSleep(); };
            recordItem.Click += delegate { Settings.RecordLogs = !Settings.RecordLogs; RefreshChecks(); };
            bridgeItem.Click += delegate { SetBridge(!Settings.BridgeEnabled); };
            var openItem = new ToolStripMenuItem(T("打开窗口", "Open Window"));
            openItem.Font = new Font(openItem.Font, FontStyle.Bold);
            openItem.Click += delegate { ShowWindow(); };
            var version = new ToolStripMenuItem(AppName.Display + " " + Application.ProductVersion) { Enabled = false };
            var quit = new ToolStripMenuItem(T("退出", "Quit"));
            quit.Click += delegate { if (ConfirmQuit()) Quit(); };
            var menu = new ContextMenuStrip();
            menu.Items.AddRange(new ToolStripItem[] { statusItem, trafficItem, new ToolStripSeparator(), openItem, portItem, bridgeItem, loginItem, awakeItem, recordItem,
                new ToolStripSeparator(), version, quit });
            icon.ContextMenuStrip = menu;
            icon.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath) ?? SystemIcons.Application;
            icon.Text = AppName.Display;
            icon.DoubleClick += delegate { ShowWindow(); };
            icon.Visible = true;
            engine = new Engine(Settings.SelectedPort, null, false, 0);
            engine.BridgeEnabled = Settings.BridgeEnabled;
            RefreshChecks();
            // 脚本同步：没填同步码时，从这台电脑原来的 PowerShell 同步终端里读出来。
            if (!ScriptSync.ValidKey(Settings.SyncKey))
            {
                string agentFolder;
                string found = ScriptSync.FindKey(out agentFolder);
                if (found != null)
                {
                    Settings.SyncKey = found;
                    // 文件放到原来同步终端的同一个目录（没手动改过目录时）
                    if (Settings.SyncFolderIsDefault && agentFolder != null) Settings.SyncFolder = agentFolder;
                }
            }
            sync.Line += line =>
            {
                try { invoker.BeginInvoke(new Action(() => AddSyncLine(line))); }
                catch (InvalidOperationException) { }
            };
            syncTimer.Interval = 15000;
            syncTimer.Tick += delegate { if (Settings.SyncAuto) sync.Start(Settings.SyncFolder, true); };
            syncTimer.Start();
            if (Settings.SyncAuto) sync.Start(Settings.SyncFolder, true);
            engine.LogReceived += item =>
            {
                Records.Add(item);
                try { invoker.BeginInvoke(new Action(() => { if (window != null && window.Visible) window.ReloadRecords(); })); }
                catch (InvalidOperationException) { }
            };
            engine.BoardInfo += message =>
            {
                try { invoker.BeginInvoke(new Action(() => { boardInfo = message; Apply(connectedPort, lastProblem); })); }
                catch (InvalidOperationException) { }
            };
            engine.SetupReply += reply =>
            {
                try { invoker.BeginInvoke(new Action(() => { if (window != null) window.ShowSetupReply(reply); })); }
                catch (InvalidOperationException) { }
            };
            engine.DebugLine += line =>
            {
                try { invoker.BeginInvoke(new Action(() => AddLog(line))); }
                catch (InvalidOperationException) { }
            };
            engine.FallbackChanged += value =>
            {
                try { invoker.BeginInvoke(new Action(() => { boardOnCellular = value; Apply(connectedPort, lastProblem); })); }
                catch (InvalidOperationException) { }
            };
            engine.StateChanged += (port, problem) =>
            {
                try { invoker.BeginInvoke(new Action(() => Apply(port, problem))); }
                catch (InvalidOperationException) { }
            };
            engine.Start();
            timer.Interval = 2000;
            timer.Tick += delegate
            {
                RefreshTraffic();
                if (stopSignal.WaitOne(0)) Quit();
            };
            timer.Start();
            showTimer.Interval = 300;
            showTimer.Tick += delegate { if (showSignal.WaitOne(0)) ShowWindow(); };
            showTimer.Start();
            StartBoardScan();
            // 打开程序就显示窗口（不只缩在托盘里）；关窗口才收进托盘，桥接照常运行。
            ShowWindow();
        }

        Dictionary<string, object> boardInfo;
        string lastBoardText;

        static string Field(Dictionary<string, object> message, string name)
        {
            object value;
            return message != null && message.TryGetValue(name, out value) && value != null ? value.ToString() : null;
        }

        static string NetName(string net)
        {
            if (net == "usb") return T("这台电脑（桥接）", "this PC (bridge)");
            if (net == "wifi") return "Wi‑Fi";
            if (net == "cellular") return "4G";
            return T("没有网络", "no network");
        }

        /// 板子信息一行：型号 · 脚本版本 · 当前线路。老脚本（780 1.3.x）只回 ready，不带这些。
        string BoardText()
        {
            if (connectedPort == null) return null;
            var parts = new List<string>();
            string model = Field(boardInfo, "model"), version = Field(boardInfo, "ver"), net = Field(boardInfo, "net");
            parts.Add(T("板子：", "Board: ") + (string.IsNullOrEmpty(model) ? T("型号未上报", "model unknown") : model));
            parts.Add(T("脚本 ", "script ") + (version ?? T("较旧版本", "older version")));
            if (net != null) parts.Add(T("当前线路：", "using ") + NetName(net));
            return string.Join("  ·  ", parts);
        }

        bool? BoardHasWifi()
        {
            object value;
            if (boardInfo != null && boardInfo.TryGetValue("wifi", out value) && value is bool) return (bool)value;
            return null;
        }

        bool BoardUsbOnly()
        {
            object value;
            return boardInfo != null && boardInfo.TryGetValue("usb_only", out value) && value is bool && (bool)value;
        }

        /// 窗口上方的提示：上网顺序（默认顺序，App「上网方式」里可以改）；板子连着 Wi‑Fi 时建议关桥接。
        string BridgeHint(out bool warn)
        {
            warn = false;
            if (connectedPort == null) return null;
            string net = Field(boardInfo, "net"), nic = Field(boardInfo, "bridge");
            if (!Settings.BridgeEnabled && nic == "True")
            {
                warn = true;
                return T("板子脚本较旧，还不认「关闭桥接」，仍在用这台电脑上网。升级到 2.4.1 以上才能关；现在要停只能退出本程序。",
                         "The board's script is too old to honour 'bridge off' and still uses this PC. Update it to 2.4.1+, or quit this app.");
            }
            string order;
            if (BoardUsbOnly())
                order = T("这块板只走电脑上网：桥接是它唯一的线路，关掉桥接或退出本程序它就离线。",
                          "This board only uses this PC: turning the bridge off or quitting takes it offline.");
            else if (BoardHasWifi() == true)
                order = T("上网顺序：Wi‑Fi 优先；Wi‑Fi 断了才走这台电脑（桥接）；都不通才用 4G（App「上网方式」里可以改）。关掉桥接或退出本程序，板子就不会走这台电脑。",
                          "Order: Wi‑Fi first; this PC only when Wi‑Fi is down; 4G last (changeable in the app). Turn the bridge off or quit and the board won't use this PC.");
            else
                order = T("上网顺序：这台电脑（桥接）优先，电脑断了才用 4G（App「上网方式」里可以改）。关掉桥接或退出本程序，板子就改走 4G。",
                          "Order: this PC first, 4G when the PC link is down (changeable in the app). Turn the bridge off or quit and the board switches to 4G.");
            if (Settings.BridgeEnabled && net == "wifi")
            {
                warn = true;
                return T("板子已经连上 Wi‑Fi，建议关闭桥接（开着也只是备用）。", "The board is on Wi‑Fi. You can turn the bridge off (it's only a standby now).") + "\n" + order;
            }
            return order;
        }

        void SetBridge(bool on)
        {
            if (!on && connectedPort != null && BoardUsbOnly() &&
                MessageBox.Show(window != null && window.Visible ? window : null,
                    T("这块板只走电脑上网，关掉桥接它马上离线（收不到短信、打不了电话）。确定关闭？", "This board only uses this PC. Turning the bridge off takes it offline. Continue?"),
                    AppName.Display, MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.OK)
            {
                RefreshChecks();
                return;
            }
            Settings.BridgeEnabled = on;
            engine.BridgeEnabled = on;
            RefreshChecks();
            AddLog("[Bridge] " + (on ? T("桥接已打开：板子可以经这台电脑上网", "Bridge on") : T("桥接已关闭：板子不走这台电脑（日志、配 Wi‑Fi 照常）", "Bridge off")));
            Apply(connectedPort, lastProblem);
        }

        /// 用户点退出：连着板子时先说清楚退出后会怎样。
        bool ConfirmQuit()
        {
            if (connectedPort == null) return true;
            string text;
            if (BoardUsbOnly() && Settings.BridgeEnabled)
                text = T("这块板只走电脑上网，退出后它会离线（收不到短信、打不了电话）。确定退出？", "This board only uses this PC. Quitting takes it offline. Quit anyway?");
            else if (Settings.BridgeEnabled)
                text = T("退出后板子不再走这台电脑上网，会按上网顺序改走 Wi‑Fi 或 4G。确定退出？", "After quitting, the board stops using this PC and switches to Wi‑Fi or 4G. Quit?");
            else
                text = T("桥接已关闭，退出不影响板子上网，只是看不到串口日志。确定退出？", "The bridge is off, so quitting won't affect the board. Quit?");
            return MessageBox.Show(window != null && window.Visible ? window : null, text, AppName.Display,
                MessageBoxButtons.OKCancel, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) == DialogResult.OK;
        }

        void AddSyncLine(string line)
        {
            syncLines.Add(line);
            if (syncLines.Count > 300) syncLines.RemoveRange(0, 100);
            if (window != null) window.AppendSyncLog(line);
        }

        void Apply(string port, Problem? problem)
        {
            bool connectionChanged = port != connectedPort;
            connectedPort = port;
            lastProblem = problem;
            if (port == null) boardInfo = null;
            string net = Field(boardInfo, "net"), nic = Field(boardInfo, "bridge");
            if (port != null && !Settings.BridgeEnabled) statusItem.Text = net != null && net != "usb"
                ? T("已连接：桥接已关闭，板子现在走 ", "Connected (bridge off): the board is using ") + NetName(net)
                : T("已连接：桥接已关闭，板子不走这台电脑", "Connected (bridge off): the board isn't using this PC");
            else if (port != null && nic == "False") statusItem.Text = T("已连接：板子建不起桥接网卡，没法用这台电脑上网", "Connected, but the board can't set up the bridge network");
            else if (port != null && boardOnCellular) statusItem.Text = T("已连接：电脑线路太差，板子暂时走 4G", "Connected: PC link is poor; the board is on 4G for now");
            else if (port != null && net != null && net != "usb") statusItem.Text = T("已连接：板子现在走 ", "Connected: the board is using ") + NetName(net) + T("，这台电脑备用", "; this PC is standby");
            else if (port != null) statusItem.Text = T("已连接：板子正在用这台电脑的网络", "Connected: the board is using this PC's network");
            else if (problem == Problem.NoPort) statusItem.Text = T("未连接：没有找到串口，请插好板子", "Not connected: no serial port. Plug in the board.");
            else if (problem == Problem.NoAnswer) statusItem.Text = T("未连接：串口没有回应（板子还在开机，或脚本太旧）", "Not connected: no reply (the board is starting, or its script is too old).");
            else if (problem == Problem.PortBusy) statusItem.Text = T("未连接：串口被占用，请关闭 LuaTools 等程序", "Not connected: port in use. Close LuaTools or similar apps.");
            else if (problem == Problem.DownloadMode) statusItem.Text = T("未连接：板子在下载模式，请重新插拔 USB", "Not connected: board is in download mode. Replug USB.");
            else if (problem == Problem.SelectedUnavailable) statusItem.Text = T("未连接：选择的串口打不开，可改回自动识别", "Not connected: can't open that port. Try Automatic.");
            else if (problem == Problem.SelectedNoAnswer) statusItem.Text = T("未连接：选择的串口没有回应，可改回自动识别", "Not connected: that port didn't reply. Try Automatic.");
            trafficItem.Visible = port != null;
            string boardText = BoardText();
            if (window != null) window.SetBoard(boardText, T, BoardHasWifi());
            bool warn;
            string hint = BridgeHint(out warn);
            if (window != null) window.SetBridgeHint(hint, warn);
            // 托盘提示最长 63 个字符
            string tip = AppName.Display + "\n" + statusItem.Text;
            icon.Text = tip.Length > 63 ? tip.Substring(0, 63) : tip;
            UpdateSleep();
            RefreshTraffic();
            if (window != null) window.SetConnectedPort(port);
            // 每 2 秒都会收到 ready：状态没变就不重复写日志。
            string logLine = "[Bridge] " + statusItem.Text + (port == null ? "" : "  " + port);
            if (logLine + boardText == lastLogged) return;
            lastLogged = logLine + boardText;
            AddLog(logLine + (boardText == null || boardText == lastBoardText ? "" : "  " + boardText));
            lastBoardText = boardText;
            if (connectionChanged) boardScanNow = true;   // 连上/断开/换板：刷新板子列表
        }

        void AddLog(string line)
        {
            string stamped = DateTime.Now.ToString("HH:mm:ss") + "  " + line;
            logLines.Add(stamped);
            bool trimmed = logLines.Count > MaxLogLines;
            if (trimmed) logLines.RemoveRange(0, logLines.Count - MaxLogLines + 200);
            if (window == null) return;
            if (trimmed) window.SetLog(logLines);
            else window.AppendLog(stamped);
        }

        void ShowWindow()
        {
            if (window == null)
            {
                window = new MainWindow(T, icon.Icon);
                window.PortChosen += Choose;
                window.BoardRefreshRequested += delegate { boardScanNow = true; };
                window.Hidden += delegate { windowVisible = false; };
                window.SettingsChanged += delegate { RefreshChecks(); UpdateSleep(); };
                window.QuitRequested += delegate { if (ConfirmQuit()) Quit(); };
                window.BridgeToggled += on => SetBridge(on);
                window.SyncNowRequested += delegate { sync.Start(Settings.SyncFolder, false); };
                foreach (string line in syncLines) window.AppendSyncLog(line);
                window.LogCleared += delegate { logLines.Clear(); };
                window.WifiScanRequested += delegate { engine.SendSetup(new Dictionary<string, object> { { "cmd", "scan" } }); };
                window.WifiSubmitted += (name, secret) =>
                    engine.SendSetup(new Dictionary<string, object> { { "cmd", "wifi" }, { "ssid", name }, { "pwd", secret } });
                window.SetLog(logLines);
            }
            window.RefreshSettings();
            window.SetConnectedPort(connectedPort);
            window.SetBoard(BoardText(), T, BoardHasWifi());
            bool hintWarn;
            window.SetBridgeHint(BridgeHint(out hintWarn), hintWarn);
            window.ReloadRecords();
            RefreshTraffic();
            windowVisible = true;
            boardScanNow = true;   // 打开窗口立刻刷一遍板子列表
            window.Show();
            if (window.WindowState == FormWindowState.Minimized) window.WindowState = FormWindowState.Normal;
            window.Activate();
        }

        void RefreshTraffic()
        {
            if (window != null) window.ShowStatus(statusItem.Text, connectedPort == null ? null : T("本次已转发 ", "Forwarded ") + (Interlocked.Read(ref engine.BytesForwarded) / 1048576.0).ToString("0.0") + T(" MB", " MB this session"));
            if (connectedPort == null) return;
            string megabytes = (Interlocked.Read(ref engine.BytesForwarded) / 1048576.0).ToString("0.0");
            trafficItem.Text = T("本次已转发 " + megabytes + " MB", "Forwarded " + megabytes + " MB this session");
        }

        void RefreshChecks()
        {
            loginItem.Checked = Settings.OpenAtLogin;
            awakeItem.Checked = Settings.KeepAwake;
            recordItem.Checked = Settings.RecordLogs;
            bridgeItem.Checked = Settings.BridgeEnabled;
            engine.RecordEnabled = Settings.RecordLogs;
            if (window != null) window.RefreshSettings();
        }

        /// 只阻止系统休眠，屏幕照常熄灭。电脑睡着后板子会退回 4G，没流量的卡就断了。
        void UpdateSleep()
        {
            bool wanted = connectedPort != null && Settings.KeepAwake;
            SetThreadExecutionState(wanted ? EsContinuous | EsSystemRequired : EsContinuous);
        }

        /// 每次打开菜单都重新列出串口，这样新插的设备马上能选。
        void BuildPortMenu()
        {
            portItem.DropDownItems.Clear();
            string selected = Settings.SelectedPort;
            var automatic = new ToolStripMenuItem(T("自动识别（推荐）", "Automatic (Recommended)")) { Checked = selected == null };
            automatic.Click += delegate { Choose(null); };
            portItem.DropDownItems.Add(automatic);
            var devices = Devices.List();
            if (devices.Count > 0) portItem.DropDownItems.Add(new ToolStripSeparator());
            foreach (var device in devices)
            {
                string port = device.Port;
                string title = (device.Name == "" ? "" : device.Name + "  ") + port;
                if (port == connectedPort) title += T("（正在使用）", " (In Use)");
                var entry = new ToolStripMenuItem(title) { Checked = port == selected };
                entry.Click += delegate { Choose(port); };
                portItem.DropDownItems.Add(entry);
            }
            if (selected != null && !devices.Any(d => d.Port == selected))
            {
                portItem.DropDownItems.Add(new ToolStripMenuItem(selected + T("（未插入）", " (Not Connected)")) { Checked = true, Enabled = false });
            }
        }

        void Choose(string port)
        {
            Settings.SelectedPort = port;
            engine.SelectPort(port);
        }

        void StartBoardScan()
        {
            boardScanThread = new Thread(BoardScanLoop) { IsBackground = true };
            boardScanThread.Start();
        }

        void BoardScanLoop()
        {
            while (!boardScanStop)
            {
                if (windowVisible) ScanBoardsOnce();
                // 约 12 秒一轮；boardScanNow 可提前唤醒。
                for (int i = 0; i < 120 && !boardScanStop && !boardScanNow; i++) Thread.Sleep(100);
                boardScanNow = false;
            }
        }

        /// 列一遍当前串口：正在桥接的那块用引擎现成的信息，其余快速握手探测，再交给界面刷新。
        void ScanBoardsOnce()
        {
            // 直接读引用字段：引用读取是原子的；万一这一瞬间和 boardInfo 不一致，下一轮（连接变化会立刻触发）就修正。
            // 不走 Invoke，避免退出时扫描线程卡在 Invoke、UI 线程卡在 Join，互相等满超时。
            string connected = connectedPort;
            Dictionary<string, object> info = boardInfo;
            string selected = Settings.SelectedPort;

            var rows = new List<BoardEntry>();
            // 「自动识别」伪行：点它让引擎自己挑。
            rows.Add(new BoardEntry
            {
                IsAuto = true,
                Port = null,
                Active = selected == null,
                Status = selected == null ? T("当前（自动识别）", "Current (automatic)") : T("自动识别", "Automatic"),
                PortLabel = T("自动识别（推荐）", "Automatic (Recommended)")
            });

            List<SerialDevice> devices;
            try { devices = Devices.List(); }
            catch (Exception) { devices = new List<SerialDevice>(); }
            foreach (var dev in devices)
            {
                var entry = new BoardEntry { Port = dev.Port, Active = selected == dev.Port, PortLabel = (dev.Name == "" ? "" : dev.Name + "  ") + dev.Port };
                if (dev.Port == connected)
                {
                    entry.Connected = true;
                    FillEntry(entry, info);
                    entry.Status = T("正在使用", "In Use");
                }
                else if (selected == null && connected == null)
                {
                    // 自动查找还没连上前，引擎在轮询各个串口，不探测以免和它抢同一个口。
                    entry.Status = T("未连接", "Not connected");
                }
                else
                {
                    bool busy;
                    var probed = BoardProbe.Probe(dev.Port, out busy);
                    if (probed != null) { FillEntry(entry, probed); entry.Status = T("已就绪", "Ready"); }
                    else if (busy) entry.Status = T("被占用", "Busy");
                    else entry.Status = T("无回应", "No reply");
                }
                rows.Add(entry);
            }

            try { invoker.BeginInvoke(new Action(() => { if (window != null && !window.IsDisposed) window.SetBoards(rows, connected); })); }
            catch (Exception) { }
        }

        static void FillEntry(BoardEntry entry, Dictionary<string, object> info)
        {
            if (info == null) return;
            string model = Field(info, "model"), ver = Field(info, "ver"), net = Field(info, "net");
            entry.Model = string.IsNullOrEmpty(model) ? T("型号未上报", "model unknown") : model;
            entry.Version = ver ?? T("较旧版本", "older version");
            entry.Net = net == null ? "" : NetName(net);
        }

        void Quit()
        {
            timer.Stop();
            showTimer.Stop();
            syncTimer.Stop();
            statusItem.Text = T("正在退出…", "Quitting…");
            boardScanStop = true;
            if (boardScanThread != null) boardScanThread.Join(2000);
            engine.Stop();
            SetThreadExecutionState(EsContinuous);
            icon.Visible = false;
            icon.Dispose();
            if (window != null) { window.AllowClose = true; window.Close(); }
            ExitThread();
        }
    }

    static class Program
    {
        const string StopEventName = "SimVoiceBridge.Stop";
        const string ShowEventName = "SimVoiceBridge.Show";

        // 命令行模式给自动测试用，不显示界面：--cli [--port COM3] [--tcp-link IP:端口] [--allow-private] [--dns-port 端口] [--list-ports] [--record-dir 目录] [--setup-scan]
        static string Option(string[] args, string name)
        {
            int index = Array.IndexOf(args, name);
            return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
        }

        static int RunCommandLine(string[] args)
        {
            string log = Option(args, "--log");
            TextWriter output = log == null ? Console.Out : new StreamWriter(log, false) { AutoFlush = true };
            if (args.Contains("--list-ports"))
            {
                foreach (var device in Devices.List()) output.WriteLine(device.Port + " | " + device.Name + " | " + device.Vendor);
                output.Flush();
                return 0;
            }
            // --speedtest [名称]：只测速不桥接，给自动测试和排查用。
            int speedIndex = Array.IndexOf(args, "--speedtest");
            if (speedIndex >= 0)
            {
                string name = speedIndex + 1 < args.Length && !args[speedIndex + 1].StartsWith("-") ? args[speedIndex + 1].ToUpperInvariant() : null;
                NodeList.Refresh();
                var chosen = NodeList.Current.Where(x => name == null || x.Name == name).ToArray();
                foreach (var server in chosen)
                {
                    SpeedTest.Run(server, line => output.WriteLine(line));
                    output.WriteLine();
                }
                output.Flush();
                return chosen.Length == 0 ? 2 : 0;
            }
            string dns = Option(args, "--dns-port");
            var engine = new Engine(Option(args, "--port"), Option(args, "--tcp-link"), args.Contains("--allow-private"), dns == null ? 0 : int.Parse(dns));
            engine.StateChanged += (port, problem) => { output.WriteLine("STATE " + port + " " + problem); output.Flush(); };
            engine.FallbackChanged += value => { output.WriteLine("FALLBACK " + value); output.Flush(); };
            engine.DebugLine += line => { output.WriteLine("DBG " + line); output.Flush(); };
            engine.BoardInfo += message =>
            {
                object model, ver, net, wifi;
                message.TryGetValue("model", out model); message.TryGetValue("ver", out ver);
                message.TryGetValue("net", out net); message.TryGetValue("wifi", out wifi);
                output.WriteLine("BOARD " + model + " " + ver + " " + net + " " + wifi); output.Flush();
            };
            engine.SetupReply += reply => { output.WriteLine("SETUP " + new JavaScriptSerializer().Serialize(reply)); output.Flush(); };
            // --setup-scan：连上板子后让它扫一次 Wi‑Fi（给自动测试用）。
            if (args.Contains("--setup-scan"))
                engine.StateChanged += (port, problem) => { if (port != null) engine.SendSetup(new Dictionary<string, object> { { "cmd", "scan" } }); };
            string recordDir = Option(args, "--record-dir");
            if (recordDir != null)
            {
                Records.Folder = recordDir;
                engine.RecordEnabled = true;
                engine.LogReceived += Records.Add;
            }
            engine.Start();
            using (var stop = new EventWaitHandle(false, EventResetMode.ManualReset, StopEventName))
            {
                stop.Reset();   // 上一个实例留下的信号不算数
                stop.WaitOne();
            }
            engine.Stop();
            output.WriteLine("STOPPED");
            output.Flush();
            return 0;
        }

        [STAThread]
        static int Main(string[] args)
        {
            if (args.Contains("--signal-stop"))
            {
                try
                {
                    using (var stop = EventWaitHandle.OpenExisting(StopEventName)) stop.Set();
                }
                catch (WaitHandleCannotBeOpenedException) { return 1; }
                return 0;
            }
            if (args.Contains("--cli")) return RunCommandLine(args);

            bool first;
            using (var single = new Mutex(true, "SimVoiceBridge.SingleInstance", out first))
            using (var stop = new EventWaitHandle(false, EventResetMode.ManualReset, StopEventName))
            using (var show = new EventWaitHandle(false, EventResetMode.AutoReset, ShowEventName))
            {
                // 已经在运行：不重复启动，打开已有的窗口。
                if (!first) { show.Set(); return 0; }
                stop.Reset();
                // 从旧版（SimVoice Bridge）升级上来：开机自启开着的话重新登记一次，指向这个新 exe、删掉旧项。
                try { if (Settings.OpenAtLogin) Settings.OpenAtLogin = true; } catch { }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new TrayApp(stop, show));
                GC.KeepAlive(single);
            }
            return 0;
        }
    }
}
