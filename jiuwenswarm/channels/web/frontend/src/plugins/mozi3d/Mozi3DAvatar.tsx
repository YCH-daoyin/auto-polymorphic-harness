import { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, type VRM } from '@pixiv/three-vrm';
import { subscribeSpeechAudio } from '../../utils/tts';

interface Mozi3DAvatarProps {
  modelUrl: string;
  portraitSrc: string;
  assistantName: string;
}

/**
 * 可回退的 3D/VRM 侧栏形象插件。
 * - 由侧栏按需 lazy 加载；关闭开关或删除本目录即回退静态图片。
 * - 未载入 VRM 模型时显示静态图与提示，不影响其它界面。
 * - 当前口型先用音频 RMS 驱动 VRM 的 aa 口型；正式的 viseme 时间轴待接入。
 */
export default function Mozi3DAvatar({ modelUrl, portraitSrc, assistantName }: Mozi3DAvatarProps) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    const host = hostRef.current;
    if (!modelUrl) {
      setError('选择本地 .vrm 模型试用（文件只在本机浏览器加载）');
      return;
    }
    if (!host) return;
    setError('');
    let disposed = false;
    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(28, 1, 0.1, 20);
    camera.position.set(0, 1.25, 1.75);
    camera.lookAt(0, 1.05, 0);
    const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.0;
    renderer.setSize(196, 264);
    renderer.domElement.style.width = '100%';
    renderer.domElement.style.height = '100%';
    renderer.domElement.style.display = 'block';
    host.appendChild(renderer.domElement);
    scene.add(new THREE.AmbientLight(0xffffff, 0.9));
    const keyLight = new THREE.DirectionalLight(0xfff4e6, 1.4);
    keyLight.position.set(1.2, 2.2, 2);
    scene.add(keyLight);
    const fillLight = new THREE.DirectionalLight(0xffe6ef, 0.6);
    fillLight.position.set(-1.5, 0.8, 1.5);
    scene.add(fillLight);

    let vrm: VRM | null = null;
    let rafId = 0;
    let mouth = 0;
    let blinkUntil = 0;
    let nextBlink = performance.now() + 3500;
    let audioEl: HTMLAudioElement | null = null;
    let audioCtx: AudioContext | null = null;
    let analyser: AnalyserNode | null = null;

    const lerpExpr = (name: string, weight: number) => {
      try {
        vrm?.expressionManager?.setValue(name, weight);
      } catch { /* ignore */ }
    };

    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));
    loader.load(
      modelUrl,
      (gltf) => {
        if (disposed) return;
        const loaded = gltf.userData.vrm as VRM | undefined;
        if (!loaded) {
          setError('该文件不是 VRM 模型');
          return;
        }
        vrm = loaded;
        if ((vrm.meta as { metaVersion?: string } | undefined)?.metaVersion === '0') {
          vrm.scene.rotation.y = Math.PI;
        }
        scene.add(vrm.scene);
        vrm.scene.traverse((child) => {
          const mesh = child as THREE.Mesh;
          if (!mesh.isMesh || !mesh.material) return;
          const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
          mats.forEach((mat) => {
            const std = mat as THREE.MeshStandardMaterial;
            if ('metalness' in std) std.metalness = 0;
            if ('roughness' in std) std.roughness = 0.88;
            std.side = THREE.DoubleSide;
          });
        });
        // 按模型实际包围盒自动构图，任何尺寸的 VRM 都能完整落在 196x264 框内
        const box = new THREE.Box3().setFromObject(vrm.scene);
        const size = box.getSize(new THREE.Vector3());
        const center = box.getCenter(new THREE.Vector3());
        camera.aspect = 196 / 264;
        camera.updateProjectionMatrix();
        const fovRad = THREE.MathUtils.degToRad(camera.fov);
        const distH = size.y / (2 * Math.tan(fovRad / 2));
        const distW = size.x / (2 * Math.tan(fovRad / 2) * camera.aspect);
        const dist = Math.max(distH, distW) * 1.12 + size.z * 0.3;
        camera.position.set(center.x, center.y + size.y * 0.03, center.z + dist);
        camera.lookAt(center.x, center.y, center.z);
        const clock = new THREE.Clock();
        const render = () => {
          if (disposed) return;
          const delta = clock.getDelta();
          const now = performance.now();
          if (now > nextBlink) {
            blinkUntil = now + 150;
            nextBlink = now + 3600 + Math.random() * 1800;
          }
          let target = 0;
          if (audioEl && !audioEl.ended && !audioEl.paused && analyser) {
            const buf = new Uint8Array(analyser.fftSize);
            analyser.getByteTimeDomainData(buf);
            let sum = 0;
            for (let i = 0; i < buf.length; i += 1) {
              const v = (buf[i] - 128) / 128;
              sum += v * v;
            }
            const rms = Math.sqrt(sum / buf.length);
            target = Math.max(0, Math.min(0.55, (rms - 0.01) * 5));
          }
          mouth += (target - mouth) * Math.min(1, delta * 16);
          lerpExpr('aa', mouth);
          lerpExpr('blink', now < blinkUntil ? 1 : 0);
          vrm?.update(delta);
          renderer.render(scene, camera);
          rafId = requestAnimationFrame(render);
        };
        render();
      },
      undefined,
      () => {
        if (!disposed) setError('VRM 模型加载失败，请换一个文件试试');
      },
    );

    const stopAudio = () => {
      try { analyser?.disconnect(); } catch { /* ignore */ }
      try { if (audioCtx && audioCtx.state !== 'closed') void audioCtx.close(); } catch { /* ignore */ }
      analyser = null;
      audioCtx = null;
      audioEl = null;
    };
    const offSpeech = subscribeSpeechAudio((audio) => {
      stopAudio();
      if (!audio) return;
      audioEl = audio;
      try {
        const AC = window.AudioContext
          || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
        if (!AC) return;
        audioCtx = new AC();
        const src = audioCtx.createMediaElementSource(audio);
        analyser = audioCtx.createAnalyser();
        analyser.fftSize = 512;
        src.connect(analyser);
        analyser.connect(audioCtx.destination);
        void audioCtx.resume?.();
      } catch {
        // 已有分析器或不支持 WebAudio 时退化为播放状态开合
        analyser = null;
      }
    });

    return () => {
      disposed = true;
      offSpeech();
      stopAudio();
      if (rafId) cancelAnimationFrame(rafId);
      try { vrm?.scene.removeFromParent(); } catch { /* ignore */ }
      renderer.dispose();
      renderer.domElement.remove();
    };
  }, [modelUrl]);

  if (error) {
    return (
      <div className="mozi3d-fallback" data-testid="mozi3d-fallback">
        <img src={portraitSrc} alt={assistantName} className="moxxiaoyu-sidebar__portrait" />
        <span className="mozi3d-hint">{error}</span>
      </div>
    );
  }
  return <div ref={hostRef} className="mozi3d-canvas" data-testid="mozi3d-canvas" />;
}
