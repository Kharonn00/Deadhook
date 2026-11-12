// frontend/src/utils/AmbientAudio.ts

/**
 * Generates minimal ambient sound and magnetic chimes with WebAudio.
 * Audio stays muted until the visitor enables sound explicitly.
 */
export class AmbientAudioController {
  private ctx: AudioContext | null = null;
  private masterGain: GainNode | null = null;
  private droneOscA: OscillatorNode | null = null;
  private droneOscB: OscillatorNode | null = null;
  private enabled = false;
  private lastChimeTime = 0;

  public isEnabled(): boolean {
    return this.enabled;
  }

  public toggle(): boolean {
    if (!this.enabled) {
      this.enable();
    } else {
      this.disable();
    }
    return this.enabled;
  }

  public enable(): void {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;

    if (!this.ctx) {
      this.ctx = new AudioCtx();
      this.masterGain = this.ctx.createGain();
      this.masterGain.gain.value = 0.0001;

      const filter = this.ctx.createBiquadFilter();
      filter.type = 'lowpass';
      filter.frequency.value = 260;

      this.droneOscA = this.ctx.createOscillator();
      this.droneOscA.type = 'sine';
      this.droneOscA.frequency.value = 55;

      this.droneOscB = this.ctx.createOscillator();
      this.droneOscB.type = 'triangle';
      this.droneOscB.frequency.value = 82.41;

      const oscBGain = this.ctx.createGain();
      oscBGain.gain.value = 0.28;

      this.droneOscA.connect(filter);
      this.droneOscB.connect(oscBGain);
      oscBGain.connect(filter);
      filter.connect(this.masterGain);
      this.masterGain.connect(this.ctx.destination);

      this.droneOscA.start();
      this.droneOscB.start();
    }

    if (this.ctx.state === 'suspended') {
      void this.ctx.resume();
    }

    if (this.masterGain && this.ctx) {
      this.masterGain.gain.cancelScheduledValues(this.ctx.currentTime);
      this.masterGain.gain.setTargetAtTime(0.055, this.ctx.currentTime, 0.35);
    }

    this.enabled = true;
  }

  public disable(): void {
    this.enabled = false;
    if (this.masterGain && this.ctx) {
      this.masterGain.gain.cancelScheduledValues(this.ctx.currentTime);
      this.masterGain.gain.setTargetAtTime(0.0001, this.ctx.currentTime, 0.2);
    }
  }

  /**
   * Plays a subtle icy harmonic click when an Electron plate separates.
   */
  public playMagneticTick(intensity = 0.5): void {
    if (!this.enabled || !this.ctx || !this.masterGain) return;
    const now = this.ctx.currentTime;
    if (now - this.lastChimeTime < 0.09) return;
    this.lastChimeTime = now;

    const osc = this.ctx.createOscillator();
    const env = this.ctx.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(620 + intensity * 380, now);
    osc.frequency.exponentialRampToValueAtTime(340, now + 0.14);

    env.gain.setValueAtTime(0.001, now);
    env.gain.linearRampToValueAtTime(0.18 * Math.min(1, intensity), now + 0.015);
    env.gain.exponentialRampToValueAtTime(0.0001, now + 0.16);

    osc.connect(env);
    env.connect(this.masterGain);
    osc.start(now);
    osc.stop(now + 0.18);
  }

  public dispose(): void {
    try {
      this.droneOscA?.stop();
      this.droneOscB?.stop();
      void this.ctx?.close();
    } catch {
      // Ignore audio teardown errors on closed contexts
    }
    this.ctx = null;
    this.masterGain = null;
    this.droneOscA = null;
    this.droneOscB = null;
    this.enabled = false;
  }
}
