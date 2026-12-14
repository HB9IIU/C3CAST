using opentuner;
using opentuner.MediaSources.Minitiouner.HardwareInterfaces;
using Serilog;
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Threading;

namespace QocastPlayer.Receiver
{
    public enum ReceiverState
    {
        Disconnected,   // tuner not found / unplugged
        Waiting,        // tuner ready, no frequency from QOCAST yet
        Tuning,         // tuned, no signal locked
        Locked          // signal locked, stream flowing
    }

    // The tuner chosen in player.json: opens it, retries every 5 s while it is missing,
    // tunes it, and copies the received stream into Stream while the signal is locked.
    // Replaces OpenTuner's MinitiounerSource without its panels, recorders and streamers.
    public sealed class ReceiverService : IDisposable
    {
        public const uint MinIfKhz = 144000;
        public const uint MaxIfKhz = 2450000;
        private const int RetryMs = 5000;
        private const int ThreadStopMs = 3000;

        private readonly PlayerConfig _config;
        private readonly object _lock = new object();
        private readonly ManualResetEvent _stopEvent = new ManualResetEvent(false);
        private Thread _supervisor;

        // the session currently owning the tuner (null while disconnected)
        private Session _session;

        // last accepted request, re-applied after the tuner is plugged in again
        private TuneRequest _lastRequest;

        // a PicoTuner on the network: its two channels, used instead of a USB session
        private PicoEthernetReceiver _net1, _net2;
        private UdpTsSender _netUdp1, _netUdp2;
        private volatile bool _netLocked1, _netLocked2;
        private TunerStatus _netStatus2;

        public bool IsNetwork { get { return _config.receiver_type == "picotuner_eth"; } }

        private ReceiverState _state = ReceiverState.Disconnected;
        private TunerStatus _lastStatus;

        // station name etc. from the stream (OpenTuner's TSParserThread, fed while locked)
        private readonly TSParserThread _parser;
        private TSStatus _service;

        // received transport stream, read by the video player; oldest bytes are dropped when full
        public CircularBuffer Stream { get; } = new CircularBuffer(GlobalDefines.CircularBufferStartingCapacity);

        // raised on a worker thread
        public event Action<ReceiverState> StateChanged;

        public ReceiverService(PlayerConfig config)
        {
            _config = config;
            _parser = new TSParserThread(OnService);
        }

        public string HardwareName { get; private set; }

        // loopback UDP port the locked stream is sent to, 0 = not sent
        public int TsUdpPort { get; set; }

        public ReceiverState State
        {
            get { lock (_lock) return _state; }
        }

        public TuneRequest LastRequest
        {
            get { lock (_lock) return _lastRequest; }
        }

        public TunerStatus LastStatus
        {
            get { lock (_lock) return _lastStatus; }
        }

        public bool Connected
        {
            get { lock (_lock) return _net1 != null || _session != null; }
        }

        // ---- second channel: a PicoTuner (USB or network) or a MiniTiouner Pro 2 ----
        // The Player stays the only owner of the USB device: channel 2's stream goes out by UDP on this
        // computer, to a second player window (Player 2) that tunes it through the same API ("tuner": 2).

        public int Tuner2UdpPort { get; set; } = 5002;

        private TuneRequest _lastRequest2;

        public TuneRequest LastRequest2
        {
            get { lock (_lock) return _lastRequest2; }
        }

        public bool SecondChannel
        {
            get { lock (_lock) return _net2 != null || (_session != null && _session.HasSecond); }
        }

        public bool Tuner2Locked
        {
            get { lock (_lock) return _net2 != null ? _netLocked2 : _session != null && _session.Locked2; }
        }

        public double? Tuner2Mer
        {
            get
            {
                lock (_lock)
                {
                    if (_net2 != null)
                        return _netStatus2 == null ? (double?)null : Convert.ToDouble(_netStatus2.T1P2_mer) / 10;
                    return _lastStatus == null ? (double?)null : Convert.ToDouble(_lastStatus.T2P1_mer) / 10;
                }
            }
        }

        public void Tune2(long rfKhz, long symbolRateKsps, bool direct = false)
        {
            string error = CheckTune(rfKhz, symbolRateKsps, direct);
            if (error != null)
                throw new ArgumentOutOfRangeException(nameof(rfKhz), error);

            long ifKhz = direct ? rfKhz : rfKhz - _config.lnb_offset_khz;
            var request = new TuneRequest(rfKhz, (uint)ifKhz, (uint)symbolRateKsps, direct);
            Session session;
            lock (_lock)
            {
                _lastRequest2 = request;
                session = _session;
            }

            Log.Information("Tune channel 2: {Rf} kHz (IF {If} kHz), {Sr} kS/s", rfKhz, ifKhz, symbolRateKsps);
            if (_net2 != null)
            {
                _netLocked2 = false;
                _net2.Tune(request.RfKhz, request.IfKhz, request.SymbolRateKsps);
            }
            else if (session != null && session.HasSecond)
                session.Tune2(request);
        }

        private void OnService(TSStatus status)
        {
            TSStatus previous;
            lock (_lock)
            {
                previous = _service;
                _service = status;
            }
            if (previous == null || previous.ServiceName != status.ServiceName)
                Log.Information("Receiver: station {Name} ({Provider})", status.ServiceName, status.ServiceProvider);
        }

        // service name / provider of the locked station, null until known
        public TSStatus Service
        {
            get { lock (_lock) return _service; }
        }

        public void Start()
        {
            // runs for the whole player life (it has no stop of its own), never cleared:
            // clearing it while it waits inside a packet would make it spin
            new Thread(_parser.worker_thread) { Name = "TS parser", IsBackground = true }.Start();

            if (IsNetwork)
            {
                StartNetwork();
                return;
            }

            _supervisor = new Thread(SupervisorLoop) { Name = "Receiver", IsBackground = true };
            _supervisor.Start();
        }

        // QOCAST found the tuner and gives it as "<ip>-<base port>" in QOCAST_TUNER_SERIAL
        private void StartNetwork()
        {
            string target = Environment.GetEnvironmentVariable("QOCAST_TUNER_SERIAL") ?? "";
            string[] parts = target.Split('-');
            if (parts.Length != 2 || !IPAddress.TryParse(parts[0], out IPAddress address) || !int.TryParse(parts[1], out int basePort))
            {
                Log.Error("Receiver: no network tuner address (\"{Target}\")", target);
                return;
            }
            try
            {
                _netUdp1 = TsUdpPort > 0 ? new UdpTsSender(TsUdpPort) : null;
                _netUdp2 = new UdpTsSender(Tuner2UdpPort);
                _net1 = new PicoEthernetReceiver(parts[0], basePort, 1, NetworkStatus, NetworkStream);
                _net2 = new PicoEthernetReceiver(parts[0], basePort, 2, NetworkStatus2, NetworkStream2);
            }
            catch (SocketException ex)
            {
                // the ports are taken: another program is receiving from this tuner
                Log.Error("Receiver: network tuner ports not free: " + ex.Message);
                _net1?.Dispose();
                _net1 = null;
                return;
            }
            HardwareName = "PicoTuner Ethernet";
            Log.Information("Receiver: network PicoTuner at {Address}, base port {Port}", address, basePort);
            SetState(ReceiverState.Waiting);
        }

        private void NetworkStatus(TunerStatus status, bool locked)
        {
            if (status != null)
                status.T1P2_rf_input = 1;           // the tune command always says input A
            lock (_lock)
            {
                _lastStatus = status;
                if (!locked)
                    _service = null;
            }
            if (locked && !_netLocked1)
            {
                Stream.Clear();
                lock (_netUdp1 ?? _netUdp2)
                    _netUdp1?.Reset();
            }
            _netLocked1 = locked;
            SetState(status == null ? ReceiverState.Disconnected : locked ? ReceiverState.Locked : ReceiverState.Tuning);
        }

        private void NetworkStream(byte[] data)
        {
            if (!_netLocked1)
                return;
            CircularBuffer parserQueue = _parser.parser_ts_data_queue;
            foreach (byte value in data)
            {
                Stream.Enqueue(value);
                parserQueue.Enqueue(value);
            }
            if (_netUdp1 != null)
                lock (_netUdp1)
                    _netUdp1.Feed(data, data.Length);
        }

        private void NetworkStatus2(TunerStatus status, bool locked)
        {
            lock (_lock)
                _netStatus2 = status;
            if (locked && !_netLocked2)
                lock (_netUdp2)
                    _netUdp2.Reset();
            _netLocked2 = locked;
        }

        private void NetworkStream2(byte[] data)
        {
            if (_netLocked2)
                lock (_netUdp2)
                    _netUdp2.Feed(data, data.Length);
        }

        // RF frequency as QOCAST sends it; the LNB offset from player.json is taken off here.
        // direct = QOCAST's local mode: the frequency goes to the tuner as it is (the Pluto's
        // uplink, no LNB), and LNB power stays off.
        // Returns null when the tuner can receive it, otherwise a short error code for the API.
        public string CheckTune(long rfKhz, long symbolRateKsps, bool direct = false)
        {
            long ifKhz = direct ? rfKhz : rfKhz - _config.lnb_offset_khz;
            if (ifKhz < MinIfKhz || ifKhz > MaxIfKhz)
                return "invalid_frequency";
            if (symbolRateKsps < 1 || symbolRateKsps > 10000)
                return "invalid_symbol_rate";
            return null;
        }

        public void Tune(long rfKhz, long symbolRateKsps, bool direct = false)
        {
            string error = CheckTune(rfKhz, symbolRateKsps, direct);
            if (error != null)
                throw new ArgumentOutOfRangeException(nameof(rfKhz), error);

            long ifKhz = direct ? rfKhz : rfKhz - _config.lnb_offset_khz;
            var request = new TuneRequest(rfKhz, (uint)ifKhz, (uint)symbolRateKsps, direct);
            Session session;
            lock (_lock)
            {
                _lastRequest = request;
                session = _session;
            }

            Log.Information("Tune {Rf} kHz (IF {If} kHz), {Sr} kS/s", rfKhz, ifKhz, symbolRateKsps);
            if (_net1 != null)
            {
                _netLocked1 = false;
                Stream.Clear();
                lock (_lock)
                    _service = null;
                SetState(ReceiverState.Tuning);
                _net1.Tune(request.RfKhz, request.IfKhz, request.SymbolRateKsps);
            }
            else if (session != null)
                session.Tune(request);
        }

        public void Dispose()
        {
            _stopEvent.Set();
            if (_supervisor != null && !_supervisor.Join(ThreadStopMs * 3))
                Log.Warning("Receiver: supervisor did not stop in time");
            _net1?.Dispose();
            _net2?.Dispose();
        }

        private void SupervisorLoop()
        {
            while (!_stopEvent.WaitOne(0))
            {
                Session session = Session.Open(this);
                if (session == null)
                {
                    SetState(ReceiverState.Disconnected);
                    if (_stopEvent.WaitOne(RetryMs))
                        break;
                    continue;
                }

                TuneRequest resume, resume2;
                lock (_lock)
                {
                    _session = session;
                    resume = _lastRequest;
                    resume2 = _lastRequest2;
                }
                HardwareName = session.HardwareName;
                SetState(resume == null ? ReceiverState.Waiting : ReceiverState.Tuning);
                if (resume != null)
                    session.Tune(resume);
                if (resume2 != null && session.HasSecond)
                    session.Tune2(resume2);

                // until the tuner is lost or the player closes
                WaitHandle.WaitAny(new WaitHandle[] { _stopEvent, session.Lost });

                lock (_lock)
                    _session = null;
                session.Close();
                Stream.Clear();

                if (!_stopEvent.WaitOne(0))
                {
                    Log.Warning("Receiver: tuner lost, retrying");
                    SetState(ReceiverState.Disconnected);
                    if (_stopEvent.WaitOne(RetryMs))
                        break;
                }
            }
            SetState(ReceiverState.Disconnected);
        }

        private void SetState(ReceiverState state)
        {
            lock (_lock)
            {
                if (_state == state)
                    return;
                _state = state;
            }
            Log.Information("Receiver: " + state);
            StateChanged?.Invoke(state);
        }

        // ---- one connection to the tuner, from open to unplug/close ----

        private sealed class Session
        {
            private readonly ReceiverService _owner;
            private readonly MTHardwareInterface _hardware;
            private readonly ConcurrentQueue<TunerConfig> _configQueue = new ConcurrentQueue<TunerConfig>();
            private readonly NimThread _nim;
            private readonly Thread _nimThread;
            private readonly Thread _tsThread;
            private readonly ManualResetEvent _lost = new ManualResetEvent(false);
            private readonly AutoResetEvent _tsWake = new AutoResetEvent(false);

            private volatile bool _closing;
            private volatile bool _locked;
            private volatile bool _awaitingRetune;

            // Unsteady lock (it keeps dropping): the demodulator can lock beside the signal
            // (e.g. half a symbol rate off) and stay stuck there. A fresh search fixes it.
            private const int UnsteadyLosses = 3;
            private static readonly TimeSpan UnsteadyWindow = TimeSpan.FromSeconds(15);
            private readonly Queue<DateTime> _lockLosses = new Queue<DateTime>();
            private DateTime _lastFreshSearch = DateTime.MinValue;
            private volatile bool _streaming;

            // channel 2 (PicoTuner only); its thread starts with the first channel-2 tune
            private volatile bool _locked2;
            private volatile bool _awaitingRetune2;
            private volatile bool _streaming2;
            private Thread _ts2Thread;
            private readonly AutoResetEvent _ts2Wake = new AutoResetEvent(false);

            public bool IsPico { get { return _hardware is PicoTunerInterface; } }
            // channel 2: a PicoTuner, or a MiniTiouner Pro 2 whose second stream port was opened
            private readonly bool _hasTs2;
            public bool HasSecond { get { return IsPico || _hasTs2; } }
            public bool Locked2 { get { return _locked2; } }

            public string HardwareName { get; }
            public WaitHandle Lost { get { return _lost; } }

            private Session(ReceiverService owner, MTHardwareInterface hardware, string name, bool hasTs2)
            {
                _owner = owner;
                _hardware = hardware;
                HardwareName = name;
                _hasTs2 = hasTs2;

                _nim = new NimThread(_configQueue, hardware, OnNimStatus, () => _lost.Set());
                _nimThread = new Thread(_nim.worker_thread) { Name = "Nim", IsBackground = true };
                _tsThread = new Thread(TsLoop) { Name = "TS", IsBackground = true };

                hardware.hw_ts_led(0, false);
                hardware.hw_ts_led(1, false);

                _nimThread.Start();
                _tsThread.Start();
            }

            // same steps as OpenTuner's MinitiounerSource.hardware_init, one tuner only
            private enum Attempt
            {
                MiniTiouner,            // FTDI ports recognised by their names
                PicoTuner,
                MiniTiounerFallback     // FTDI ports with unknown names: 0 and 1, as OpenTuner does
            }

            // receiver_type "auto" (default): MiniTiouner, then PicoTuner, then unknown MiniTiouner variants
            public static Session Open(ReceiverService owner)
            {
                Attempt[] attempts;
                switch (owner._config.receiver_type)
                {
                    case "minitiouner": attempts = new[] { Attempt.MiniTiouner, Attempt.MiniTiounerFallback }; break;
                    case "picotuner": attempts = new[] { Attempt.PicoTuner }; break;
                    default: attempts = new[] { Attempt.MiniTiouner, Attempt.PicoTuner, Attempt.MiniTiounerFallback }; break;
                }

                foreach (Attempt attempt in attempts)
                {
                    Session session = TryOpen(owner, attempt);
                    if (session != null)
                        return session;
                }
                Log.Information("Receiver: no tuner found");
                return null;
            }

            private static Session TryOpen(ReceiverService owner, Attempt attempt)
            {
                MTHardwareInterface hardware = attempt == Attempt.PicoTuner
                    ? (MTHardwareInterface)new PicoTunerInterface()
                    : new FTDIInterface();

                try
                {
                    uint i2c_port = 99, ts_port = 99, ts_port2 = 99;
                    string name = "Unknown";

                    byte err = hardware.hw_detect(ref i2c_port, ref ts_port, ref ts_port2, ref name);
                    if (attempt == Attempt.MiniTiounerFallback)
                    {
                        if (err != 0)           // fewer than two FTDI ports: no MiniTiouner at all
                        {
                            hardware.hw_close();
                            return null;
                        }
                        i2c_port = 0;
                        ts_port = 1;
                        name = "MiniTiouner (unknown variant)";
                    }
                    else if (i2c_port == 99 || ts_port == 99)
                    {
                        hardware.hw_close();
                        return null;
                    }

                    Log.Information("Receiver: opening " + name + " (i2c " + i2c_port + ", ts " + ts_port + ", second ts "
                        + (ts_port2 == 99 ? "none found" : ts_port2.ToString()) + ")");
                    // second stream port (tuner 2): only a MiniTiouner Pro 2 opens it (channel 2); any other tuner uses tuner 1 only
                    uint ts2_port = 99;
                    if (attempt == Attempt.MiniTiouner && name == "Minitiouner Pro 2" && ts_port2 != 99)
                        ts2_port = ts_port2;
                    lock (MiniTiounerCount.DriverLock)
                        err = hardware.hw_init(i2c_port, ts_port, ts2_port);
                    // the second port of a Pro 2 can refuse to open once (seen on a user's PC): ask again
                    for (int again = 1; err != 0 && ts2_port != 99 && again <= 5; again++)
                    {
                        Log.Warning("Receiver: open with the second stream port failed, trying again ({Again} of 5)", again);
                        hardware.hw_close();
                        Thread.Sleep(500);
                        lock (MiniTiounerCount.DriverLock)
                            err = hardware.hw_init(i2c_port, ts_port, ts2_port);
                    }
                    if (err != 0 && ts2_port != 99)
                    {
                        // the second port would not open: as before, channel 1 alone
                        Log.Warning("Receiver: second stream port did not open, channel 1 only");
                        hardware.hw_close();
                        ts2_port = 99;
                        lock (MiniTiounerCount.DriverLock)
                            err = hardware.hw_init(i2c_port, ts_port, 99);
                    }
                    if (err != 0)
                    {
                        if (attempt != Attempt.PicoTuner)       // PicoTuner: "not plugged in" ends here too
                            Log.Warning("Receiver: open failed, error " + err);
                        hardware.hw_close();
                        return null;
                    }

                    Log.Information("Receiver: opened " + name + ", second stream port " + (ts2_port != 99 ? "open" : "not opened"));
                    return new Session(owner, hardware, name, ts2_port != 99);
                }
                catch (Exception ex)
                {
                    // missing driver DLL, device busy (another program has the tuner), ...
                    Log.Warning("Receiver: open failed: " + ex.Message);
                    try { hardware.hw_close(); } catch { }
                    return null;
                }
            }

            public void Tune(TuneRequest request)
            {
                PlayerConfig config = _owner._config;
                bool inputB = config.rf_input == "B";
                bool pico = _hardware is PicoTunerInterface;
                byte psu = config.lnb_power == "vertical" ? (byte)1 : config.lnb_power == "horizontal" ? (byte)2 : (byte)0;
                if (request.Direct)
                    psu = 0;        // local mode: an antenna or the Pluto on the input, never LNB voltage

                var tunerConfig = new TunerConfig
                {
                    tuner = 1,
                    frequency = request.IfKhz,
                    symbol_rate = request.SymbolRateKsps,
                    rf_input = inputB ? nim.NIM_INPUT_BOTTOM : nim.NIM_INPUT_TOP,
                    tone_22kHz_P1 = config.tone_22khz,
                    // PicoTuner: one LNB voltage for both inputs, driven only by the "B" channel (as in OpenTuner)
                    lnba_psu = pico || inputB ? (byte)0 : psu,
                    lnbb_psu = pico || inputB ? psu : (byte)0
                };

                // a new station: old stream bytes must not reach the player, and status
                // reads still showing the old station are ignored until the tuner was set
                _awaitingRetune = true;
                StopStreaming();
                _locked = false;
                _owner.SetState(ReceiverState.Tuning);

                _configQueue.Enqueue(tunerConfig);
                _nim.Wake();
            }

            // channel 2: same LNB and input settings as channel 1, demodulator and tuner 2
            public void Tune2(TuneRequest request)
            {
                Log.Information("Receiver: channel 2 tune, IF {If} kHz, {Rate} kS/s", request.IfKhz, request.SymbolRateKsps);
                PlayerConfig config = _owner._config;
                bool inputB = config.rf_input == "B";
                byte psu = config.lnb_power == "vertical" ? (byte)1 : config.lnb_power == "horizontal" ? (byte)2 : (byte)0;
                if (request.Direct)
                    psu = 0;

                var tunerConfig = new TunerConfig
                {
                    tuner = 2,
                    frequency = request.IfKhz,
                    symbol_rate = request.SymbolRateKsps,
                    rf_input = inputB ? nim.NIM_INPUT_BOTTOM : nim.NIM_INPUT_TOP,
                    tone_22kHz_P1 = config.tone_22khz,
                    // PicoTuner: one LNB voltage, driven by "B"; a Pro 2: the supply of the chosen input, as channel 1
                    lnba_psu = IsPico || inputB ? (byte)0 : psu,
                    lnbb_psu = IsPico || inputB ? psu : (byte)0
                };

                lock (_ts2Wake)
                {
                    if (_ts2Thread == null)
                    {
                        _ts2Thread = new Thread(Ts2Loop) { Name = "TS2", IsBackground = true };
                        _ts2Thread.Start();
                    }
                }

                _awaitingRetune2 = true;
                _streaming2 = false;
                _locked2 = false;

                _configQueue.Enqueue(tunerConfig);
                _nim.Wake();
            }

            // channel 2 lock, from the second demodulator
            private void HandleStatus2(TunerStatus status)
            {
                if (_awaitingRetune2)
                {
                    if (!status.T2P1_reset)
                        return;
                    _awaitingRetune2 = false;
                }

                bool locked = status.T2P1_demod_status >= 2 && !status.T2P1_reset;
                if (locked == _locked2)
                    return;

                _locked2 = locked;
                Log.Information("Receiver: channel 2 lock " + (locked ? "on" : "off"));
                _streaming2 = locked;
                if (locked)
                    _ts2Wake.Set();
            }

            // channel 2's stream (endpoint TS1) goes out by UDP in 7-packet datagrams, starting at a
            // packet boundary (three 0x47 sync bytes 188 bytes apart)
            private void Ts2Loop()
            {
                byte[] data = new byte[4096];
                var pending = new List<byte>();
                bool reading = false, synced = false;
                // every 10 s while locked: bytes read, failed reads, whether packets were found (no data must show too)
                long rateBytes = 0, sentBytes = 0;
                int failedReads = 0;
                DateTime rateSince = DateTime.UtcNow;
                IPEndPoint target = new IPEndPoint(IPAddress.Loopback, _owner.Tuner2UdpPort);

                using (var udp = new UdpClient())
                {
                    try
                    {
                        while (!_closing)
                        {
                            if (!_streaming2)
                            {
                                reading = false;
                                _ts2Wake.WaitOne(500);
                                continue;
                            }

                            if (!reading)
                            {
                                _hardware.transport_flush(PicoTunerInterface.TS1);
                                pending.Clear();
                                synced = false;
                                reading = true;
                                rateBytes = sentBytes = 0;
                                failedReads = 0;
                                rateSince = DateTime.UtcNow;
                            }

                            double seconds = (DateTime.UtcNow - rateSince).TotalSeconds;
                            if (seconds >= 10)
                            {
                                Log.Information("Receiver: channel 2 stream {Rate} kbit/s, sent {Sent} kbit/s to UDP {Port}, packets found {Synced}, failed reads {Failed}",
                                    (int)(rateBytes * 8 / seconds / 1000), (int)(sentBytes * 8 / seconds / 1000), _owner.Tuner2UdpPort, synced, failedReads);
                                rateBytes = sentBytes = 0;
                                failedReads = 0;
                                rateSince = DateTime.UtcNow;
                            }

                            uint dataRead = 0;
                            if (_hardware.transport_read(PicoTunerInterface.TS1, ref data, ref dataRead) != 0)
                            {
                                failedReads++;
                                Thread.Sleep(10);
                                continue;
                            }

                            rateBytes += dataRead;
                            if (!_streaming2 || _closing)
                                continue;

                            for (int c = 0; c < dataRead; c++)
                                pending.Add(data[c]);

                            while (!synced && pending.Count >= 377)
                            {
                                if (pending[0] == 0x47 && pending[188] == 0x47 && pending[376] == 0x47)
                                    synced = true;
                                else
                                    pending.RemoveAt(0);
                            }

                            while (synced && pending.Count >= 1316)
                            {
                                try { udp.Send(pending.GetRange(0, 1316).ToArray(), 1316, target); }
                                catch (SocketException) { }     // nobody listens (yet): the stream is simply dropped
                                pending.RemoveRange(0, 1316);
                                sentBytes += 1316;
                            }
                        }
                    }
                    catch (Exception ex)
                    {
                        if (!_closing)
                            Log.Error(ex, "Receiver: channel 2 stream read stopped");
                    }
                }
            }

            private void OnNimStatus(TunerStatus status)
            {
                if (_closing)
                    return;

                lock (_owner._lock)
                    _owner._lastStatus = status;

                if (_ts2Thread != null)
                {
                    try { HandleStatus2(status); }
                    catch (Exception ex) { Log.Warning("Receiver: channel 2 status: " + ex.Message); }
                }

                // T1P2_reset marks the first status read after the tuner was set
                if (_awaitingRetune)
                {
                    if (!status.T1P2_reset)
                        return;
                    _awaitingRetune = false;
                }

                bool locked = status.T1P2_demod_status >= 2 && !status.T1P2_reset;
                if (locked == _locked)
                    return;

                _locked = locked;
                Log.Information("Receiver: lock " + (locked ? "on" : "off"));
                _hardware.hw_ts_led(0, locked);

                if (locked)
                    StartStreaming();
                else
                    StopStreaming();

                _owner.SetState(locked ? ReceiverState.Locked : ReceiverState.Tuning);

                if (!locked)
                    SearchAgainIfUnsteady();
            }

            private void SearchAgainIfUnsteady()
            {
                DateTime now = DateTime.UtcNow;
                _lockLosses.Enqueue(now);
                while (_lockLosses.Count > 0 && now - _lockLosses.Peek() > UnsteadyWindow)
                    _lockLosses.Dequeue();
                if (_lockLosses.Count < UnsteadyLosses || now - _lastFreshSearch < UnsteadyWindow)
                    return;

                TuneRequest request = _owner.LastRequest;
                if (request == null)
                    return;
                _lastFreshSearch = now;
                _lockLosses.Clear();
                Log.Information("Receiver: lock keeps dropping, searching again");
                Tune(request);
            }

            private void StartStreaming()
            {
                _owner.Stream.Clear();
                _streaming = true;
                _tsWake.Set();
            }

            private void StopStreaming()
            {
                _streaming = false;
                _owner.Stream.Clear();
                lock (_owner._lock)
                    _owner._service = null;
            }

            // replaces OpenTuner's TSThread: reads only while locked, stops when asked
            private void TsLoop()
            {
                byte[] data = new byte[4096];
                bool reading = false;
                long rateBytes = 0;
                DateTime rateSince = DateTime.UtcNow;
                // the stream also goes out by UDP while locked (a web page re-encodes it); nothing is sent unlocked
                UdpTsSender udp = _owner.TsUdpPort > 0 ? new UdpTsSender(_owner.TsUdpPort) : null;

                try
                {
                    while (!_closing)
                    {
                        if (!_streaming)
                        {
                            reading = false;
                            _tsWake.WaitOne(500);
                            continue;
                        }

                        if (!reading)
                        {
                            // throw away what the tuner buffered before the lock
                            _hardware.transport_flush(PicoTunerInterface.TS2);
                            _owner.Stream.Clear();
                            udp?.Reset();
                            reading = true;
                            rateBytes = 0;
                            rateSince = DateTime.UtcNow;
                        }

                        uint dataRead = 0;
                        if (_hardware.transport_read(PicoTunerInterface.TS2, ref data, ref dataRead) != 0)
                        {
                            Thread.Sleep(10);
                            continue;
                        }

                        if (!_streaming || _closing)
                            continue;

                        CircularBuffer parserQueue = _owner._parser.parser_ts_data_queue;
                        for (int c = 0; c < dataRead; c++)
                        {
                            _owner.Stream.Enqueue(data[c]);
                            parserQueue.Enqueue(data[c]);
                        }
                        udp?.Feed(data, (int)dataRead);

                        // stream rate in the log every 10 s, to see that data flows
                        rateBytes += dataRead;
                        double seconds = (DateTime.UtcNow - rateSince).TotalSeconds;
                        if (seconds >= 10)
                        {
                            Log.Information("Receiver: stream {Rate} kbit/s", (int)(rateBytes * 8 / seconds / 1000));
                            rateBytes = 0;
                            rateSince = DateTime.UtcNow;
                        }
                    }
                }
                catch (Exception ex)
                {
                    if (!_closing)
                    {
                        Log.Error(ex, "Receiver: stream read stopped");
                        _lost.Set();
                    }
                }
                finally
                {
                    udp?.Dispose();
                }
            }

            public void Close()
            {
                _closing = true;
                _streaming = false;
                _nim.Stop();
                _tsWake.Set();
                _streaming2 = false;
                _ts2Wake.Set();
                if (_ts2Thread != null && !_ts2Thread.Join(ThreadStopMs))
                    Log.Warning("Receiver: channel 2 thread did not stop in time");

                if (!_nimThread.Join(ThreadStopMs))
                    Log.Warning("Receiver: nim thread did not stop in time");
                if (!_tsThread.Join(ThreadStopMs))
                    Log.Warning("Receiver: TS thread did not stop in time");

                try
                {
                    _hardware.hw_ts_led(0, false);
                }
                catch { }   // tuner may already be unplugged

                try
                {
                    _hardware.hw_close();
                }
                catch (Exception ex)
                {
                    Log.Warning("Receiver: close: " + ex.Message);
                }
                Log.Information("Receiver: tuner released");
            }
        }
    }

    public sealed class TuneRequest
    {
        public TuneRequest(long rfKhz, uint ifKhz, uint symbolRateKsps, bool direct = false)
        {
            RfKhz = rfKhz;
            IfKhz = ifKhz;
            SymbolRateKsps = symbolRateKsps;
            Direct = direct;
        }

        public long RfKhz { get; }
        public uint IfKhz { get; }
        public uint SymbolRateKsps { get; }
        public bool Direct { get; }
    }
}
