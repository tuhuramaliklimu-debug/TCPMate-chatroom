// 3D moving background (Three.js, WebGL): a mint silk wave with glossy floating spheres, rings and capsules.
// Only visual and only in the browser: nothing here touches the network after the files are loaded.
// If WebGL is missing or fails, the CSS bubbles in #scene stay as the background.
import * as THREE from "three";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";

// colours of the scene for each theme (the shapes, the wave, the sky and two of the lights)
const THEMES = {
  green: {
    sky: 0xcdeedc, hemiSky: 0xf3fff8, hemiGround: 0x77b994, rim: 0x9ff0cb, wave: "#99deb9", sheen: "#e9fff3",
    palette: ["#a8ebd0", "#7fd4a9", "#b8e69e", "#ecfbf2", "#8adcc2"],   // spearmint, mint, matcha, cream, seafoam
  },
  pink: {
    sky: 0xf6d9e2, hemiSky: 0xfff4f7, hemiGround: 0xc98a9c, rim: 0xffb8cc, wave: "#efb4c5", sheen: "#fff0f4",
    palette: ["#f7c6d4", "#ee9fb6", "#f5d3c4", "#fdf0f3", "#e8a8c0"],   // blush, rose, peach, cream, pink
  },
  dark: {   // Midnight: dark glass shapes with teal and blue edge light
    sky: 0x0b1220, hemiSky: 0x3d5578, hemiGround: 0x0b1220, rim: 0x2dd4bf, wave: "#0c1d30", sheen: "#1f8a80",
    palette: ["#1f3b57", "#16525a", "#2a7f8f", "#2b3a55", "#3b5b8a"],   // navy, deep teal, teal, slate, blue
    env: 0.3, exposure: 0.85,   // dimmer reflections: the white "room" would turn the dark wave grey
  },
};

class MintWaveBackground {
  constructor(container, { theme = "green", still = false, onContextLostChange } = {}) {
    this.container = container;
    this.still = still;                // reduce motion: draw one frame, never animate
    this.frameId = 0;
    this.disposed = false;
    this.clock = new THREE.Clock();
    this.floaters = [];
    this.pointerTarget = { x: 0, y: 0 };
    this.disposables = [];

    // Software rendering (no graphics card driver) is slow: draw fewer frames and skip antialiasing.
    this.isSoftwareGl = (() => {
      try {
        const gl = document.createElement("canvas").getContext("webgl2");
        if (!gl) return true;
        const ext = gl.getExtension("WEBGL_debug_renderer_info");
        const gpu = String(gl.getParameter(ext ? ext.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
        gl.getExtension("WEBGL_lose_context")?.loseContext();
        return /SwiftShader|llvmpipe|softpipe|Software|Basic Render/i.test(gpu);
      } catch {
        return true;
      }
    })();

    const w = container.clientWidth || innerWidth;
    const h = container.clientHeight || innerHeight;
    this.renderer = new THREE.WebGLRenderer({ antialias: !this.isSoftwareGl, powerPreference: "high-performance" });
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.08;
    this.renderer.setPixelRatio(this.isSoftwareGl ? 1 : Math.min(devicePixelRatio || 1, 2));
    this.renderer.setSize(w, h);
    Object.assign(this.renderer.domElement.style, { display: "block", width: "100%", height: "100%" });
    container.appendChild(this.renderer.domElement);

    if (onContextLostChange) {           // the GPU can drop our context (e.g. driver reset)
      this.renderer.domElement.addEventListener("webglcontextlost", (e) => { e.preventDefault(); onContextLostChange(true); });
      this.renderer.domElement.addEventListener("webglcontextrestored", () => onContextLostChange(false));
    }

    // soft sky and fog (colours come from setTheme)
    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color();
    this.scene.fog = new THREE.FogExp2(0xffffff, 0.045);

    // reflections on the glossy shapes come from a built-in "room" environment
    const pmrem = new THREE.PMREMGenerator(this.renderer);
    const envTex = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    this.scene.environment = envTex;
    this.disposables.push(envTex);
    pmrem.dispose();

    this.camera = new THREE.PerspectiveCamera(45, w / h, 0.1, 60);
    this.camera.position.set(0, 1.2, 9.2);
    this.camera.lookAt(0, 0, 0);

    // lighting: sky/ground fill, warm key light, coloured rim light
    this.hemi = new THREE.HemisphereLight(0xffffff, 0xffffff, 0.95);
    this.scene.add(this.hemi);
    const keyLight = new THREE.DirectionalLight(0xfffbe9, 1.45);
    keyLight.position.set(5, 7, 6);
    this.scene.add(keyLight);
    this.rimLight = new THREE.DirectionalLight(0xffffff, 0.85);
    this.rimLight.position.set(-6, -3, -4);
    this.scene.add(this.rimLight);

    // 1. the wave: a flat grid whose points are moved up and down every frame
    this.waveGeo = new THREE.PlaneGeometry(26, 16, 48, 30);
    const posAttr = this.waveGeo.attributes.position;
    this.waveBaseZ = new Float32Array(posAttr.count);
    for (let i = 0; i < posAttr.count; i++) this.waveBaseZ[i] = posAttr.getZ(i);
    this.waveMat = new THREE.MeshPhysicalMaterial({
      roughness: 0.24, metalness: 0.05, clearcoat: 0.85, clearcoatRoughness: 0.18,
      sheen: 0.6, sheenColor: new THREE.Color(),
    });
    const waveMesh = new THREE.Mesh(this.waveGeo, this.waveMat);
    waveMesh.rotation.x = -Math.PI * 0.36;
    waveMesh.position.set(0, -2.1, -3.5);
    this.scene.add(waveMesh);
    this.disposables.push(this.waveGeo, this.waveMat);

    // 2. floating glossy shapes
    const geos = {
      sphere: new THREE.SphereGeometry(1, 28, 24),
      torus: new THREE.TorusGeometry(1, 0.34, 18, 40),
      capsule: new THREE.CapsuleGeometry(0.6, 0.9, 12, 20),
    };
    this.disposables.push(...Object.values(geos));
    // [shape, position, size, colour number in the theme palette]
    const bodies = [
      ["sphere", [-5.1, 2.2, -1.6], 1.05, 0], ["torus", [4.8, 2.4, -2.2], 0.85, 1],
      ["sphere", [-2.8, -1.3, 1.2], 0.62, 3], ["capsule", [3.6, -1.6, 0.4], 0.58, 2],
      ["sphere", [0.6, 3.1, -3.4], 1.25, 4], ["torus", [-4.4, -2.2, -2.8], 0.72, 2],
      ["sphere", [5.6, -0.4, -3.1], 0.95, 3], ["sphere", [-1.4, 2.4, 0.8], 0.44, 1],
      ["capsule", [-6.0, 0.3, -2.4], 0.52, 4], ["sphere", [2.2, 1.4, 1.4], 0.38, 0],
      ["torus", [-0.4, -2.0, -0.8], 0.55, 3], ["sphere", [6.2, 1.6, -1.2], 0.66, 0],
    ];
    bodies.forEach(([kind, pos, scale, colorIdx], idx) => {
      const mat = new THREE.MeshPhysicalMaterial({
        roughness: 0.14, metalness: 0.04, clearcoat: 1.0, clearcoatRoughness: 0.1,
        iridescence: 0.35, iridescenceIOR: 1.3,
      });
      this.disposables.push(mat);
      const mesh = new THREE.Mesh(geos[kind], mat);
      mesh.position.set(...pos);
      mesh.scale.setScalar(scale);
      mesh.rotation.set(idx * 0.7, idx * 1.1, 0);
      this.scene.add(mesh);
      // each shape gets its own speed, height and phase so they do not move in step
      this.floaters.push({
        mesh, colorIdx, basePos: new THREE.Vector3(...pos),
        speed: 0.35 + (idx % 4) * 0.11, ampY: 0.35 + (idx % 3) * 0.16, ampX: 0.18 + (idx % 2) * 0.14,
        rotSpeedX: (idx % 2 === 0 ? 1 : -1) * 0.18, rotSpeedY: (idx % 3 === 0 ? 1 : -1) * 0.22, phase: idx * 0.85,
      });
    });

    this.setTheme(theme);
    addEventListener("resize", this.handleResize);
    if (!still) addEventListener("pointermove", this.handlePointerMove);
    if (!this.isSoftwareGl) this.renderer.compile(this.scene, this.camera);
    this.tick();
  }

  // recolour the whole scene; shapes, lights and the wave keep moving as before
  setTheme(name) {
    const t = THEMES[name] || THEMES.green;
    this.scene.background.set(t.sky);
    this.scene.fog.color.set(t.sky);
    this.hemi.color.set(t.hemiSky);
    this.hemi.groundColor.set(t.hemiGround);
    this.rimLight.color.set(t.rim);
    this.waveMat.color.set(t.wave);
    this.waveMat.sheenColor.set(t.sheen);
    this.scene.environmentIntensity = t.env ?? 1;
    this.renderer.toneMappingExposure = t.exposure ?? 1.08;
    for (const f of this.floaters) f.mesh.material.color.set(t.palette[f.colorIdx]);
    if (this.still && this.camera) this.renderer.render(this.scene, this.camera);   // still mode: redraw once
  }

  // the camera leans a little toward the pointer (parallax): background moves, the glass panels do not
  handlePointerMove = (e) => {
    this.pointerTarget.x = ((e.clientX / (innerWidth || 1)) * 2 - 1) * 0.45;
    this.pointerTarget.y = (-(e.clientY / (innerHeight || 1)) * 2 + 1) * 0.28;
  };

  handleResize = () => {
    if (this.disposed) return;
    const w = this.container.clientWidth || innerWidth;
    const h = this.container.clientHeight || innerHeight;
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(w, h);
    if (this.still) this.renderer.render(this.scene, this.camera);   // still mode: redraw the one frame
  };

  // software GL: wait until the GPU work is done, then ~12 frames per second, so the page stays usable
  afterDraw(cb) {
    const gl = this.renderer.getContext();
    if (!gl || typeof gl.fenceSync !== "function") {
      this.frameId = setTimeout(cb, 80);
      return;
    }
    const sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
    gl.flush();
    const poll = () => {
      if (this.disposed) return;
      if (sync && gl.getSyncParameter(sync, gl.SYNC_STATUS) === gl.UNSIGNALED) {
        this.frameId = setTimeout(poll, 5);
      } else {
        if (sync) gl.deleteSync(sync);
        this.frameId = setTimeout(cb, 80);
      }
    };
    this.frameId = setTimeout(poll, 5);
  }

  tick = () => {
    if (this.disposed) return;
    const delta = Math.min(this.clock.getDelta(), 0.08);
    const t = this.clock.getElapsedTime();

    // wave: height of each grid point = two sine waves moving over time
    const posAttr = this.waveGeo.attributes.position;
    for (let i = 0; i < posAttr.count; i++) {
      const z = this.waveBaseZ[i] + Math.sin(posAttr.getX(i) * 0.36 + t * 0.85) * 0.55
        + Math.cos(posAttr.getY(i) * 0.44 + t * 0.65) * 0.42;
      posAttr.setZ(i, z);
    }
    posAttr.needsUpdate = true;
    this.waveGeo.computeVertexNormals();

    // shapes bob up/down, sway sideways and turn slowly
    for (const f of this.floaters) {
      f.mesh.position.y = f.basePos.y + Math.sin(t * f.speed + f.phase) * f.ampY;
      f.mesh.position.x = f.basePos.x + Math.cos(t * f.speed * 0.7 + f.phase) * f.ampX;
      f.mesh.rotation.x += delta * f.rotSpeedX;
      f.mesh.rotation.y += delta * f.rotSpeedY;
    }

    // camera eases toward the pointer target (damped, so it never jumps)
    this.camera.position.x = THREE.MathUtils.damp(this.camera.position.x, this.pointerTarget.x, 3.2, delta);
    this.camera.position.y = THREE.MathUtils.damp(this.camera.position.y, 1.2 + this.pointerTarget.y, 3.2, delta);
    this.camera.lookAt(0, 0, 0);

    this.renderer.render(this.scene, this.camera);

    if (this.still) return;                       // reduce motion: one frame only
    if (this.isSoftwareGl) this.afterDraw(this.tick);
    else this.frameId = requestAnimationFrame(this.tick);   // the browser pauses this in hidden tabs
  };
}

// Start it. On any failure (no WebGL2, old browser) the CSS bubbles stay visible instead.
const box = document.getElementById("scene");
try {
  const bg = new MintWaveBackground(box, {
    theme: document.documentElement.dataset.theme,
    still: matchMedia("(prefers-reduced-motion: reduce)").matches,
    onContextLostChange: (lost) => box.classList.toggle("webgl", !lost),
  });
  box.classList.add("webgl");                     // CSS hides the fallback bubbles
  document.addEventListener("themechange", (e) => bg.setTheme(e.detail));   // sent by app.js
} catch (err) {
  console.warn("3D background off, using the CSS one:", err);
}
