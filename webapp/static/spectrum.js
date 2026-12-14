/**
 * Read-only BATC QO-100 wideband FFT display, ported from HB9IIU's QOCAST (static/js/batc-spectrum.js).
 * Data format follows BATC's official web client: binary Uint16 FFT frames.
 *
 * Amber instrument colours, receiver pills and carrier measurement from QOCAST experimental.
 * Signal clicks tune the selected receiver; the lower slot bar selects TX independently.
 *
 * Page hooks (same names as QOCAST):
 *   window.QO_ALLOWED_MHZ   - slot centres legal for the current SR (set by the page)
 *   window.QO_WIDE          - true at 1000 kS/s: both neighbouring slots must be free too
 *   window.QO_SR_KS         - the current symbol rate in kS/s (width of the chosen-slot band)
 *   window.QO_LOCKED        - true while on air: no frequency change
 *   window.onBatcSlotSelected(centerMhz) - called when a free, legal slot is clicked
 *   window.batcSetTransmit({centerMhz, sr}|null) - actual on-air TX, SR in kS/s
 *   window.batcSetSelected(centerMhz|null), window.batcRedraw(), window.batcSlotState(centerMhz) -> true (occupied) | false | null
 */
(function () {
  'use strict';

  const FFT_URL = 'wss://eshail.batc.org.uk/wb/fft';
  const FFT_PROTOCOL = 'fft';
  const START_MHZ = 10490.5;
  const END_MHZ = 10499.5;
  const DISPLAY_FLOOR = 0.12;
  const DISPLAY_CEILING = 0.58; // Fallback until a beacon plateau is visible.
  const UNITS_PER_DB = 3276.8; // BATC FFT units per dB, as used by QOCAST.
  const BEACON_HEIGHT = 0.95; // Leave 5% of the plot above the beacon.
  const STRONG_HEIGHT = 0.88; // A station stronger than the beacon: more room, its label goes above it.
  const CHANNEL_CENTERS = Array.from({ length: 14 }, (_, index) => 10492.75 + index * 0.5);
  const canvas = document.querySelector('#spectrum');
  const status = document.querySelector('#specChip');
  const FONT = 'ui-monospace, "Cascadia Mono", Consolas, "Courier New", monospace';

  // instrument colours (the page's amber / green / red)
  const AMBER = '#f0a52c';
  const OK = '#3ecf8e';
  const BAD = '#ef5350';
  const GRID = 'rgba(108, 122, 136, .28)';
  const LABEL = '#6c7a88';

  const same = (a, b) => Math.abs(a - b) < 0.001;

  function slotAllowed(center) {
    return (window.QO_ALLOWED_MHZ || []).some((mhz) => same(mhz, center));
  }

  // A slot can be chosen when it is legal and everything it occupies is free.
  function slotSelectable(center) {
    if (!slotAllowed(center)) return false;
    const needed = window.QO_WIDE ? [center - 0.5, center, center + 0.5] : [center];
    return needed.every((mhz) => {
      for (const [slot, active] of slotStates) if (same(slot, mhz)) return active === false;
      return false;
    });
  }

  if (!canvas || !status) return;

  const context = canvas.getContext('2d');
  let socket = null;
  let reconnectTimer = null;
  let latestFrame = null;
  let renderPending = false;
  let intentionallyClosed = false;
  let slotStates = new Map();
  let selectedCenter = null;
  let displayCeiling = null, scaleFrame = null, scaleAt = null;
  const receivers = new Map();
  let transmit = null;

  const CHIP = { success: 'ok', danger: 'bad', secondary: '' };
  function setStatus(label, style) {
    status.className = 'chip ' + (CHIP[style] || '');
    const text = document.querySelector('#specChipText');
    if (text) text.textContent = label.toLowerCase();
  }

  function canvasSize() {
    const ratio = window.devicePixelRatio || 1;
    const width = Math.max(1, Math.floor(canvas.clientWidth));
    const height = Math.max(1, Math.floor(canvas.clientHeight));
    const pixelWidth = Math.floor(width * ratio);
    const pixelHeight = Math.floor(height * ratio);
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    return { width, height };
  }

  function drawTransmit(frame, points, beaconPlateau, bottom, top, frequencyX, width) {
    const half = transmit.sr * 1.35 / 2000;
    const left = Math.max(0, frequencyX(transmit.centerMhz - half));
    const right = Math.min(width, frequencyX(transmit.centerMhz + half));
    const inside = points.filter(point => point[0] >= left && point[0] <= right);
    if (inside.length < 2) return;
    const peakY = Math.min(...inside.map(point => point[1]));
    context.save();
    const gradient = context.createLinearGradient(0, peakY, 0, bottom);
    gradient.addColorStop(0, 'rgba(230, 0, 0, .55)');
    gradient.addColorStop(1, 'rgba(230, 0, 0, .08)');
    context.beginPath(); context.moveTo(inside[0][0], bottom);
    inside.forEach(point => context.lineTo(...point));
    context.lineTo(inside[inside.length - 1][0], bottom); context.closePath();
    context.fillStyle = gradient; context.fill();
    context.beginPath();
    inside.forEach((point, index) => index ? context.lineTo(...point) : context.moveTo(...point));
    context.strokeStyle = '#ff3b3b'; context.lineWidth = 2; context.stroke();
    let text = window.c3Local ? 'TX · simulated' : 'TX', color = BAD;
    if (beaconPlateau !== null && !window.c3Local) {
      const bin = mhz => Math.round((mhz - START_MHZ) * (frame.length - 1) / (END_MHZ - START_MHZ));
      const samples = Array.from(frame.slice(Math.max(0, bin(transmit.centerMhz - half * .8)),
        Math.min(frame.length, bin(transmit.centerMhz + half * .8) + 1))).sort((a, b) => a - b);
      if (samples.length) {
        const delta = (samples[Math.floor(samples.length * .75)] - beaconPlateau) / UNITS_PER_DB;
        text = `TX ${delta > 0 ? '+' : ''}${delta.toFixed(1)} dB vs beacon`;
        color = delta > 0 ? BAD : OK;
      }
    }
    context.font = `bold 15px ${FONT}`; context.textAlign = 'center';
    const halfLabel = context.measureText(text).width / 2 + 4;
    const x = Math.max(halfLabel, Math.min(width - halfLabel, (left + right) / 2));
    const y = Math.max(top + 14, peakY - 10);
    context.strokeStyle = 'rgba(0, 0, 0, .85)'; context.lineWidth = 4;
    context.strokeText(text, x, y); context.fillStyle = color; context.fillText(text, x, y);
    context.restore();
  }

  function draw(frame) {
    const { width, height } = canvasSize();
    const top = 8;
    const bottom = height - 40;
    const plotHeight = bottom - top;

    context.clearRect(0, 0, width, height);
    context.strokeStyle = GRID;
    context.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const y = top + (plotHeight * i / 4);
      context.beginPath();
      context.moveTo(0, y);
      context.lineTo(width, y);
      context.stroke();
    }

    const labels = [10490.5, 10492.5, 10494.5, 10496.5, 10498.5, 10499.5];
    context.font = `10px ${FONT}`;
    context.fillStyle = LABEL;
    labels.forEach((frequency, index) => {
      const x = index * width / (labels.length - 1);
      context.beginPath();
      context.moveTo(x, top);
      context.lineTo(x, bottom);
      context.stroke();
      context.textAlign = index === 0 ? 'left' : (index === labels.length - 1 ? 'right' : 'center');
      context.fillText(`${frequency.toFixed(1)}${index === labels.length - 1 ? ' MHz' : ''}`, x, height - 6);
    });

    function frequencyX(frequency) {
      return (frequency - START_MHZ) * width / (END_MHZ - START_MHZ);
    }

    const channelSpacing = frequencyX(CHANNEL_CENTERS[1]) - frequencyX(CHANNEL_CENTERS[0]);
    const slotWidth = Math.max(6, channelSpacing * 0.62);
    let noiseFloor = null;
    let activityThreshold = null;
    let beaconPlateau = null;
    if (frame && frame.length >= 2) {
      const sortedFrame = Array.from(frame).sort((a, b) => a - b);
      noiseFloor = sortedFrame[Math.floor(sortedFrame.length / 2)];

      const beaconStart = Math.floor((10490.8 - START_MHZ) * frame.length / (END_MHZ - START_MHZ));
      const beaconEnd = Math.ceil((10492.2 - START_MHZ) * frame.length / (END_MHZ - START_MHZ));
      const beaconSamples = Array.from(frame.slice(beaconStart, beaconEnd)).sort((a, b) => a - b);
      const beaconLevel = beaconSamples[Math.floor(beaconSamples.length / 2)];
      if (beaconLevel > noiseFloor + 1000) beaconPlateau = beaconSamples[Math.floor(beaconSamples.length * .75)];
      activityThreshold = noiseFloor + (beaconLevel - noiseFloor) * 0.5;
      if (frame !== scaleFrame) {
        scaleFrame = frame;
        const now = performance.now();
        // Use the beacon's upper plateau, ignoring isolated spike bins. Without
        // a clear beacon, retain the last scale rather than magnifying noise.
        const plateau = beaconSamples[Math.floor((beaconSamples.length - 1) * .99)] / 65535;
        if (beaconLevel > noiseFloor + 1000 && plateau > DISPLAY_FLOOR + .02) {
          let target = DISPLAY_FLOOR + (plateau - DISPLAY_FLOOR) / BEACON_HEIGHT;
          // The scale follows the strongest signal on the band, so that no plateau is ever cut off. The top 0.5 % of
          // the bins are left out (single spikes); even a 125 kS/s signal is wider than that.
          const strongest = sortedFrame[Math.floor((sortedFrame.length - 1) * .995)] / 65535;
          if (strongest > plateau + UNITS_PER_DB / 2 / 65535) {
            target = Math.max(target, DISPLAY_FLOOR + (strongest - DISPLAY_FLOOR) / STRONG_HEIGHT);
          }
          const follow = scaleAt === null ? 1 : 1 - Math.exp(-(now - scaleAt) / 1500);
          // Gain rises immediately to prevent clipping; settles down gently.
          displayCeiling = displayCeiling === null || target >= displayCeiling
            ? target : displayCeiling + (target - displayCeiling) * follow;
        }
        scaleAt = now;
      }
    }

    function slotHasTransmission(center) {
      if (activityThreshold === null) return null;
      const startIndex = Math.max(0, Math.floor((center - 0.2 - START_MHZ) * frame.length / (END_MHZ - START_MHZ)));
      const endIndex = Math.min(frame.length, Math.ceil((center + 0.2 - START_MHZ) * frame.length / (END_MHZ - START_MHZ)));
      const samples = Array.from(frame.slice(startIndex, endIndex)).sort((a, b) => a - b);
      const upperQuartile = samples[Math.floor(samples.length * 0.75)];
      return upperQuartile > activityThreshold;
    }

    slotStates = new Map();
    CHANNEL_CENTERS.forEach((center) => slotStates.set(center, slotHasTransmission(center)));
    CHANNEL_CENTERS.forEach((center) => {
      const active = slotStates.get(center);
      if (!slotAllowed(center)) context.fillStyle = '#2a343d';
      else if (active === null) context.fillStyle = '#5d6b78';
      else context.fillStyle = slotSelectable(center) ? OK : BAD;
      context.fillRect(frequencyX(center) - slotWidth / 2, bottom + 8, slotWidth, 6);
      if (selectedCenter !== null && same(center, selectedCenter)) {
        context.strokeStyle = '#ffffff';
        context.lineWidth = 2;
        context.strokeRect(frequencyX(center) - slotWidth / 2 - 2, bottom + 6, slotWidth + 4, 10);
      }
    });
    context.fillStyle = LABEL;
    context.textAlign = 'left';
    context.font = `9px ${FONT}`;
    context.fillText('500 kHz slots', 4, bottom + 24);

    // The chosen frequency: a semi-transparent band over the plot, as wide as our
    // signal (symbol rate x 1.35), under the trace so the spectrum stays visible.
    if (selectedCenter !== null && !transmit) {
      const sr = window.QO_SR_KS || 333;
      const halfMhz = sr * 1.35 / 1000 / 2;
      const left = frequencyX(selectedCenter - halfMhz);
      const right = frequencyX(selectedCenter + halfMhz);
      context.fillStyle = 'rgba(255, 90, 40, .30)';           // QOCAST's red-orange: it must not blend into the amber trace
      context.fillRect(left, top, right - left, plotHeight);
      context.strokeStyle = 'rgba(255, 120, 70, .75)';
      context.lineWidth = 1;
      context.strokeRect(left + .5, top + .5, right - left - 1, plotHeight - 1);
    }

    if (!frame || frame.length < 2) {
      context.fillStyle = LABEL;
      context.textAlign = 'center';
      context.font = `11px ${FONT}`;
      context.fillText('waiting for BATC spectrum data', width / 2, height / 2 - 8);
      return;
    }

    // Local mode: nothing of ours is on the satellite, so our signal is drawn in, as high as the output level.
    if (window.c3Local && transmit) {
      const copy = Uint16Array.from(frame);
      const level = Math.min(1, Number(document.getElementById('level')?.value || 0) / 250);
      const ceiling = displayCeiling ?? DISPLAY_CEILING;
      const height = (DISPLAY_FLOOR + (ceiling - DISPLAY_FLOOR) * (.35 + .45 * level)) * 65535;
      const bin = mhz => Math.round((mhz - START_MHZ) * (copy.length - 1) / (END_MHZ - START_MHZ));
      // Like a real DVB-S2 signal: flat top, edges sloping down in a raised cosine (roll-off 0.35), a little live noise on the top.
      const symbolHalf = transmit.sr / 2000, half = symbolHalf * 1.35, flat = symbolHalf * .65;
      const noise = (ceiling - DISPLAY_FLOOR) * 65535 * .012;
      for (let i = Math.max(0, bin(transmit.centerMhz - half)); i <= Math.min(copy.length - 1, bin(transmit.centerMhz + half)); i += 1) {
        const offset = Math.abs(START_MHZ + i * (END_MHZ - START_MHZ) / (copy.length - 1) - transmit.centerMhz);
        const shape = offset <= flat ? 1 : offset >= half ? 0 : .5 * (1 + Math.cos(Math.PI * (offset - flat) / (half - flat)));
        const ripple = (Math.random() + Math.random() - 1) * noise * shape;
        if (height > copy[i]) copy[i] = Math.max(0, Math.min(65535, copy[i] + (height - copy[i]) * shape + ripple));
      }
      frame = copy;
    }

    const points = [];
    for (let x = 0; x < width; x += 1) {
      const sourceIndex = x * (frame.length - 1) / Math.max(1, width - 1);
      const left = Math.floor(sourceIndex);
      const fraction = sourceIndex - left;
      const sample = frame[left] + fraction * (frame[Math.min(left + 1, frame.length - 1)] - frame[left]);
      const normalized = Math.max(0, Math.min(
        1,
        (sample / 65535 - DISPLAY_FLOOR) / ((displayCeiling ?? DISPLAY_CEILING) - DISPLAY_FLOOR)
      ));
      points.push([x, bottom - normalized * plotHeight]);
    }

    const gradient = context.createLinearGradient(0, top, 0, bottom);
    gradient.addColorStop(0, 'rgba(240, 165, 44, .58)');
    gradient.addColorStop(1, 'rgba(240, 165, 44, .03)');
    context.beginPath();
    context.moveTo(points[0][0], bottom);
    points.forEach((point) => context.lineTo(point[0], point[1]));
    context.lineTo(points[points.length - 1][0], bottom);
    context.closePath();
    context.fillStyle = gradient;
    context.fill();

    context.beginPath();
    points.forEach((point, index) => {
      if (index === 0) context.moveTo(point[0], point[1]);
      else context.lineTo(point[0], point[1]);
    });
    context.strokeStyle = AMBER;
    context.lineWidth = 1.5;
    context.stroke();

    // Same receiver identity colours as the pills; faded while searching, red after loss.
    for (const [number, rx] of receivers) {
      const half = rx.tuned.sr * 1.35 / 2000;
      const left = Math.max(0, frequencyX(rx.tuned.centerMhz - half));
      const right = Math.min(width, frequencyX(rx.tuned.centerMhz + half));
      if (right <= left) continue;
      const onOwnCarrier = transmit && Math.abs(rx.tuned.centerMhz - transmit.centerMhz) < Math.max(.005, transmit.sr / 4000);
      const color = rx.state === 'lost' ? '#ef5350' : number === 1 ? '#25c26e' : '#b07cff';
      if (!onOwnCarrier) {
        context.save();
        context.beginPath(); context.rect(left, top, right-left, plotHeight); context.clip();
        context.globalAlpha = rx.state === 'searching' ? .12 : .27;
        context.fillStyle = color;
        context.beginPath(); context.moveTo(points[0][0], bottom);
        points.forEach(point => context.lineTo(point[0], point[1]));
        context.lineTo(points[points.length-1][0], bottom); context.closePath(); context.fill();
        context.globalAlpha = rx.state === 'searching' ? .55 : 1;
        context.strokeStyle = color; context.beginPath();
        points.forEach((point, index) => index ? context.lineTo(...point) : context.moveTo(...point));
        context.stroke(); context.restore();
      }
    }
    if (transmit) drawTransmit(frame, points, beaconPlateau, bottom, top, frequencyX, width);
  }

  function scheduleDraw(frame) {
    latestFrame = frame;
    if (renderPending) return;
    renderPending = true;
    window.requestAnimationFrame(() => {
      renderPending = false;
      draw(latestFrame);
    });
  }

  function connect() {
    if (document.hidden || socket) return;
    intentionallyClosed = false;
    setStatus('CONNECTING', 'secondary');

    try {
      socket = new WebSocket(FFT_URL, FFT_PROTOCOL);
      socket.binaryType = 'arraybuffer';
    } catch (_error) {
      socket = null;
      scheduleReconnect();
      return;
    }

    socket.addEventListener('open', () => setStatus('LIVE', 'success'));
    socket.addEventListener('message', (event) => {
      if (event.data instanceof ArrayBuffer) {
        scheduleDraw(new Uint16Array(event.data));
      }
    });
    socket.addEventListener('close', () => {
      socket = null;
      if (!intentionallyClosed) scheduleReconnect();
    });
    socket.addEventListener('error', () => setStatus('OFFLINE', 'danger'));
  }

  function scheduleReconnect() {
    setStatus('OFFLINE', 'danger');
    if (reconnectTimer || document.hidden) return;
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, 2000);
  }

  function disconnect() {
    intentionallyClosed = true;
    if (reconnectTimer) window.clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (socket) socket.close();
    socket = null;
    setStatus('PAUSED', 'secondary');
  }

  canvas.addEventListener('click', (event) => {
    const rectangle = canvas.getBoundingClientRect();
    const x = event.clientX - rectangle.left;
    const y = event.clientY - rectangle.top;
    if (y < canvas.clientHeight - 44) {
      const frequency = START_MHZ + x * (END_MHZ - START_MHZ) / canvas.clientWidth;
      // Local mode: only our own transmitter can be heard, and it is not in the real spectrum.
      const own = window.c3Local && transmit && Math.abs(frequency - transmit.centerMhz) <= transmit.sr * 1.35 / 2000;
      const signal = window.c3Local ? (own ? transmit : null) : window.DatvSignalFinder.findSignal(latestFrame, frequency);
      const message = document.getElementById('rxSpectrumMessage');
      if (window.c3Local && !signal) { message.textContent = ''; window.c3LocalOnly?.(); return; }
      message.textContent = signal ? '' : latestFrame ? `No signal at ${frequency.toFixed(3)} MHz` : 'Waiting for spectrum data';
      if (signal && window.c3TuneReceiver) window.c3TuneReceiver(signal);
      return;
    }
    if (window.QO_LOCKED) return;   // TX slots stay locked on air; receiving remains available.
    const slotY = canvas.clientHeight - 32;
    if (Math.abs(y - slotY) > 10) return;

    const clickedFrequency = START_MHZ + x * (END_MHZ - START_MHZ) / canvas.clientWidth;
    const center = CHANNEL_CENTERS.reduce((closest, candidate) => (
      Math.abs(candidate - clickedFrequency) < Math.abs(closest - clickedFrequency) ? candidate : closest
    ));
    const spacingPixels = 0.5 * canvas.clientWidth / (END_MHZ - START_MHZ);
    const centerPixels = (center - START_MHZ) * canvas.clientWidth / (END_MHZ - START_MHZ);
    if (Math.abs(x - centerPixels) > spacingPixels * 0.31 || !slotSelectable(center)) return;

    selectedCenter = center;
    if (window.onBatcSlotSelected) window.onBatcSlotSelected(center);
    draw(latestFrame);
  });

  canvas.addEventListener('mousemove', (event) => {
    const y = event.clientY - canvas.getBoundingClientRect().top;
    const overSlots = Math.abs(y - (canvas.clientHeight - 32)) <= 10;
    canvas.style.cursor = y < canvas.clientHeight-44 || overSlots && !window.QO_LOCKED ? 'pointer' : 'default';
  });
  canvas.title = 'Click a signal to tune the selected receiver · click a green slot below to choose TX frequency';

  window.c3ReceiverState = (number, tuned, state, callsign) => {
    if (tuned) receivers.set(number, {tuned, state: state || 'searching', callsign: callsign || ''});
    else receivers.delete(number);
    draw(latestFrame);
  };

  window.batcSetTransmit = signal => {
    const next = signal && Number.isFinite(signal.centerMhz) && signal.sr > 0 ? signal : null;
    if (JSON.stringify(next) === JSON.stringify(transmit)) return;
    transmit = next; draw(latestFrame);
  };
  window.batcSetSelected = (center) => { selectedCenter = center; draw(latestFrame); };
  window.batcRedraw = () => draw(latestFrame);
  window.batcSlotState = (center) => { for (const [slot, active] of slotStates) if (same(slot, center)) return active; return null; };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) disconnect();
    else connect();
  });
  window.addEventListener('resize', () => draw(latestFrame));
  window.addEventListener('pagehide', disconnect);

  draw(null);
  connect();
}());
