// frontend/src/main.ts
import { SceneMediaCoordinator } from './controllers/SceneMediaCoordinator';

let activeCoordinator: SceneMediaCoordinator | null = null;

function mountLandingScene(): void {
  if (activeCoordinator) return;
  const stage = document.querySelector<HTMLElement>('.viewport-stage');
  const frame = document.querySelector<HTMLElement>('.scene-composition-frame');
  if (!stage || !frame) return;

  activeCoordinator = new SceneMediaCoordinator();
  void activeCoordinator.start();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', mountLandingScene, { once: true });
} else {
  mountLandingScene();
}
