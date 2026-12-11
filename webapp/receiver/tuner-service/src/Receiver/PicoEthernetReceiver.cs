using System;
using System.Collections.Generic;
using System.Globalization;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using opentuner;

namespace QocastPlayer.Receiver
{
    // A PicoTuner on the network (from HB9-MultiTiouner): it takes a text command to tune and sends status and
    // transport stream back by UDP. One object per channel; both share the status socket of the base port.
    internal sealed class PicoEthernetReceiver : IDisposable
    {
        private sealed class StatusHub
        {
            internal UdpClient Socket;
            internal readonly List<PicoEthernetReceiver> Users = new List<PicoEthernetReceiver>();
        }
        private static readonly object Sync = new object();
        private static readonly Dictionary<int, StatusHub> Hubs = new Dictionary<int, StatusHub>();
        private readonly IPAddress _address;
        private readonly int _basePort, _channel;
        private readonly Action<TunerStatus, bool> _status;
        private readonly Action<byte[]> _stream;
        private readonly UdpClient _ts, _command;
        private readonly StatusHub _hub;
        private volatile bool _stopped;
        private volatile bool _parked = true;
        private DateTime _lastStatus = DateTime.MinValue;
        private DateTime _tunedAt = DateTime.MinValue;
        private readonly object _stateLock = new object();
        private TunerStatus _last = new TunerStatus();
        private bool _locked;
        internal bool Connected { get { lock (_stateLock) return DateTime.UtcNow - _lastStatus < TimeSpan.FromSeconds(8); } }
        internal PicoEthernetReceiver(string address, int basePort, int channel, Action<TunerStatus, bool> status, Action<byte[]> stream)
        {
            _address = IPAddress.Parse(address); _basePort = basePort; _channel = channel; _status = status; _stream = stream;
            _ts = new UdpClient(basePort + 40 + channel); _ts.Client.ReceiveTimeout = 1000;
            _command = new UdpClient();
            lock (Sync)
            {
                if (!Hubs.TryGetValue(basePort, out _hub))
                {
                    _hub = new StatusHub { Socket = new UdpClient(basePort + 1) };
                    Hubs.Add(basePort, _hub);
                    var captured = _hub;
                    new Thread(() => StatusLoop(captured)) { IsBackground = true, Name = "Pico Ethernet status" }.Start();
                }
                _hub.Users.Add(this);
            }
            new Thread(StreamLoop) { IsBackground = true, Name = "Pico Ethernet stream" }.Start();
            new Thread(TimeoutLoop) { IsBackground = true, Name = "Pico Ethernet watchdog" }.Start();
        }
        internal void Tune(long rfKhz, long ifKhz, uint sr)
        {
            _parked = false; _locked = false; _last = new TunerStatus(); _tunedAt = DateTime.UtcNow;
            // the firmware's command: receiver number, frequency, LNB offset, symbol rate; always input A
            var bytes = Encoding.ASCII.GetBytes(String.Format(CultureInfo.InvariantCulture,
                "[to@wh] rcv={0},freq={1},offset={2},srate={3},fplug=A\n", _basePort % 100 + _channel, rfKhz, rfKhz - ifKhz, sr));
            _command.Send(bytes, bytes.Length, new IPEndPoint(_address, _basePort + 20 + _channel));
        }
        private static void StatusLoop(StatusHub hub)
        {
            try { while (true) { IPEndPoint sender = null; byte[] data = hub.Socket.Receive(ref sender); PicoEthernetReceiver[] users; lock (Sync) users = hub.Users.ToArray(); foreach (var user in users) if (sender.Address.Equals(user._address)) user.ReceiveStatus(Encoding.ASCII.GetString(data)); } }
            catch (ObjectDisposedException) { } catch (SocketException) { }
        }
        private void ReceiveStatus(string text)
        {
            int receiver = -1; var lines = text.Split('\n');
            foreach (string line in lines) { var v = line.Trim().Split(','); int n; if (v.Length > 1 && v[0] == "$0" && Int32.TryParse(v[1], out n)) { receiver = n; break; } }
            if (receiver != _basePort % 100 + _channel) return;
            bool? locked = null; var next = _last;
            foreach (string line in lines)
            {
                var v = line.Trim().Split(','); if (v.Length < 2) continue;
                switch (v[0])
                {
                    case "$1": locked = v[1] == "DVB-S2" || v[1] == "DVB-S1"; next.T1P2_demod_status = v[1] == "DVB-S2" ? (byte)2 : v[1] == "DVB-S1" ? (byte)3 : (byte)0; break;
                    case "$9": uint sr; if (UInt32.TryParse(v[1], out sr) && sr <= UInt32.MaxValue / 1000) next.T1P2_symbol_rate = sr * 1000; break; // WinterHill reports kS/s; TunerStatus uses symbols/s.
                    case "$12": double mer; if (Double.TryParse(v[1], NumberStyles.Float, CultureInfo.InvariantCulture, out mer)) next.T1P2_mer = (int)Math.Round(mer * 10); break;
                    case "$18": uint mode; if (UInt32.TryParse(v[1], out mode)) next.T1P2_modcode = mode; break;
                }
            }
            lock (_stateLock) { _lastStatus = DateTime.UtcNow; _last = next; if (locked.HasValue) _locked = locked.Value; }
            if (!_parked) _status(next, _locked);
        }
        private void StreamLoop()
        {
            while (!_stopped) try { IPEndPoint sender = null; byte[] data = _ts.Receive(ref sender); if (!_parked && sender.Address.Equals(_address)) _stream(data); }
            catch (SocketException) { } catch (ObjectDisposedException) { break; }
        }
        private void TimeoutLoop()
        {
            while (!_stopped) { Thread.Sleep(1000); if (!_parked && !Connected && DateTime.UtcNow - _tunedAt > TimeSpan.FromSeconds(8)) _status(null, false); }
        }
        public void Dispose()
        {
            _stopped = true; _ts.Close(); _command.Close();
            lock (Sync) { _hub.Users.Remove(this); if (_hub.Users.Count == 0) { Hubs.Remove(_basePort); _hub.Socket.Close(); } }
        }
    }
}
