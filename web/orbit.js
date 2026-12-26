/* 星空只负责装饰。即使画布不可用，登录表单和背景也能独立工作。 */
window.OrbitSky=(()=>{
  const mask=document.getElementById('loginMask');
  const canvas=document.getElementById('orbitCanvas');
  const planet=mask.querySelector('.orbit-planet');
  const motion=document.getElementById('orbitMotion');
  const shower=document.getElementById('orbitShower');
  const reduced=matchMedia('(prefers-reduced-motion: reduce)');
  const random=Math.random;
  let ctx,rect,w,h,raf=0,last=0,time=0,warpStart=null,nextMeteor=.5;
  let active=false,paused=false,still=reduced.matches,stars=[],meteors=[];
  let px=0,py=0,targetX=0,targetY=0;
  const moving=()=>active&&!paused&&!still&&!document.hidden;

  function size(){
    if(!active||still)return;
    w=canvas.clientWidth;h=canvas.clientHeight;
    rect=planet.getBoundingClientRect();
    const ratio=Math.min(devicePixelRatio||1,1.6);
    canvas.width=Math.round(w*ratio);canvas.height=Math.round(h*ratio);
    ctx.setTransform(ratio,0,0,ratio,0,0);
    ctx.globalCompositeOperation='lighter';
    stars=Array.from({length:Math.min(880,Math.max(240,Math.round(w*h/1850)))},()=>({
      x:random()*1.14-.57,y:random()*1.14-.57,z:random(),phase:random()*Math.PI*2,
      rate:.5+random()*2.5
    }));
    meteors=[];
  }

  function glow(x,y,r,color){
    const g=ctx.createRadialGradient(x,y,0,x,y,r);
    g.addColorStop(0,color);g.addColorStop(1,'transparent');
    ctx.fillStyle=g;ctx.fillRect(x-r,y-r,r*2,r*2);
  }

  // 以图内的日出和环带为锚点，光斑随不同屏幕裁切对齐。
  function orbitLights(){
    const scale=rect.width/1672;
    ctx.save();ctx.translate(rect.left,rect.top);ctx.scale(scale,scale);
    ctx.globalAlpha=.48+.25*Math.sin(time*1.3);
    glow(263,264,135,'#ffe1ca');
    for(let i=0;i<55;i++){
      const t=(i*.618+time*(.022+.004*(i%4)))%1;
      const offset=(i*37%49)-24;
      const x=1040*t;
      const y=740-136*t-365*t*t+offset;
      ctx.globalAlpha=(.5+.5*Math.sin(time*2.5+i*17))*Math.sin(t*Math.PI);
      ctx.fillStyle='#d7eaff';
      ctx.fillRect(x,y,2.6,1.6);
      if(i%5===0)glow(x,y,10,'#a0ceff');
    }
    ctx.restore();
  }

  function meteor(delay=0,x=random()*.96+.16,y=random()*.56-.12){
    if(meteors.length>=32)return;
    meteors.push({x:x*w,y:y*h,born:time+delay,life:.85+random()*.7,
      distance:Math.min(w,1360)*(.25+random()*.26),slope:.38+random()*.23});
  }

  function drawMeteors(){
    meteors=meteors.filter(m=>time<m.born+m.life);
    for(const m of meteors){
      const t=(time-m.born)/m.life;
      if(t<=0)continue;
      const x=m.x-m.distance*t,y=m.y+m.distance*t*m.slope;
      const length=Math.min(t,.28)*m.distance;
      ctx.globalAlpha=Math.sin(Math.PI*t)*.94;
      const trail=ctx.createLinearGradient(x,y,x+length,y-length*m.slope);
      trail.addColorStop(0,'#ffffff');trail.addColorStop(.2,'#9ecfffbb');trail.addColorStop(1,'#737bff00');
      ctx.strokeStyle=trail;ctx.lineWidth=1.35;
      ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x+length,y-length*m.slope);ctx.stroke();
      glow(x,y,8,'#94caff');
    }
  }

  function frame(now){
    if(!moving())return;
    raf=requestAnimationFrame(frame);
    if(last&&now-last<1000/(warpStart===null?32:60))return;
    const dt=last?Math.min(.06,(now-last)/1000):0;
    last=now;time+=dt;
    px+=(targetX-px)*dt*4;py+=(targetY-py)*dt*4;
    const warp=warpStart===null?0:Math.min(1,(now-warpStart)/800)**2;
    ctx.clearRect(0,0,w,h);
    orbitLights();
    if(time>nextMeteor){meteor();nextMeteor=time+2.2+random()*3.5;}
    drawMeteors();
    const cx=rect.left+rect.width*.287-w/2,cy=rect.top+rect.height*.528-h/2;
    const radius2=(rect.width*.202)**2;
    ctx.fillStyle='#d2e5ff';ctx.strokeStyle='#b0caff';ctx.lineWidth=1.4;
    for(const s of stars){
      const depth=.22+.78*s.z;
      const x=s.x*w+(px*28+Math.sin(time*.14+s.phase)*9)*depth;
      const y=s.y*h+(py*22+Math.cos(time*.18+s.phase)*8)*depth;
      const brightness=.54+.41*Math.sin(time*s.rate+s.phase);
      ctx.globalAlpha=brightness*depth;
      if(warp){
        // 纵深不同的粒子沿各自的视线投影向外加速。
        const k=1+warp*(1+5*depth);
        ctx.beginPath();ctx.moveTo(w/2+x*(k-warp*1.3),h/2+y*(k-warp*1.3));
        ctx.lineTo(w/2+x*k,h/2+y*k);ctx.stroke();
      }else{
        if((x-cx)**2+(y-cy)**2<radius2)continue;
        const r=.5+depth**3*1.7;
        const sx=w/2+x,sy=h/2+y;
        ctx.fillRect(sx,sy,r,r);
        if(depth>.95&&brightness>.65){
          const flare=(brightness-.65)*32;
          glow(sx,sy,flare,'#829dff99');
          ctx.fillStyle='#d2e5ff';
          ctx.fillRect(sx-flare/2,sy,flare, .7);
          ctx.fillRect(sx,sy-flare/2,.7,flare);
        }
      }
    }
    if(warp){ctx.globalAlpha=warp;glow(w/2,h/2,w*.58,'#969bff');}
    ctx.globalAlpha=1;
  }

  function sync(){
    cancelAnimationFrame(raf);last=0;
    if(!active)return;
    motion.hidden=still;shower.hidden=still||paused;
    mask.classList.toggle('is-paused',paused||still);
    motion.querySelector('span').textContent=paused?'播放动效':'暂停动效';
    if(moving())raf=requestAnimationFrame(frame);
    if(still)canvas.width=canvas.height=0;
  }
  motion.onclick=()=>{paused=!paused;sync();};
  shower.onclick=()=>{for(let i=0;i<16;i++)meteor(i*.095);};
  mask.addEventListener('pointermove',e=>{
    if(!moving()||e.pointerType!=='mouse')return;
    targetX=.5-e.clientX/w;targetY=.5-e.clientY/h;
  });
  mask.addEventListener('pointerdown',e=>{
    if(!moving()||e.target.closest('button,form'))return;
    meteor(0,e.clientX/w+.075,e.clientY/h-.04);
  });
  document.addEventListener('visibilitychange',sync);
  reduced.addEventListener('change',event=>{still=event.matches;size();sync();});
  window.addEventListener('resize',size);
  return {
    start(){
      if(!ctx)ctx=canvas.getContext('2d');
      if(!ctx)return;
      warpStart=null;
      if(!active){active=true;size();}
      sync();
    },
    warp(){
      if(!moving())return false;
      warpStart=performance.now();
      return true;
    },
    stop(){
      active=false;sync();
      canvas.width=canvas.height=0;
      meteors=[];stars=[];
    }
  };
})();
