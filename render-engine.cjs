// Run exactly one private engine alongside the Node gateway on Render.
const {execFileSync,spawn}=require('node:child_process')
const {join}=require('node:path')
const {randomBytes,hkdfSync}=require('node:crypto')
module.exports=function startEngine(){
  const env=process.env
  if(!env.JWT_SECRET || !env.MONGO_URI || !/^postgres(?:ql)?(?:\+psycopg)?:\/\//.test(env.DATABASE_URL||'')){
    throw Error('Configure JWT_SECRET, MONGO_URI and PostgreSQL DATABASE_URL on Render')
  }
  env.PUBLIC_BASE_URL=env.PUBLIC_BASE_URL || 'https://hazardliska.vercel.app'
  env.BIND_HOST='0.0.0.0'
  env.BLACKJACK_API='http://127.0.0.1:8105'
  env.WALLET_SERVICE_KEY=randomBytes(48).toString('hex')
  const node='http://127.0.0.1:'+env.PORT
  const root=join(__dirname,'livefelt')
  const opts={cwd:join(root,'apps/api'),stdio:'inherit',env:{
    PATH:env.PATH,PYTHONPATH:root,PYTHONUNBUFFERED:'1',OPENBLAS_NUM_THREADS:'1',OMP_NUM_THREADS:'1',
    DATABASE_URL:env.DATABASE_URL.replace(/^postgres(?:ql)?:/,'postgresql+psycopg:'),
    SESSION_SECRET:Buffer.from(hkdfSync('sha256',env.JWT_SECRET,'hazardliska','blackjack-session-v1',48)).toString('hex'),
    WALLET_SERVICE_KEY:env.WALLET_SERVICE_KEY,WALLET_SERVICE_URL:node+'/internal/blackjack/wallet',
    HAZARD_IDENTITY_URL:node+'/blackjack/identity',COOKIE_SECURE:'true',DEBUG_SAVE_RAW_FRAMES:'false',
    PUBLIC_BASE_URL:env.PUBLIC_BASE_URL,CORS_ORIGINS:env.PUBLIC_BASE_URL,
    VISION_WORKER_KEY:env.VISION_WORKER_KEY||'',VISION_LOW_CPU:'1',MODEL_PATH:'services/vision/models/lgd-gen3.onnx'
  }}
  const python=join(__dirname,'.blackjack-runtime/bin/python')
  execFileSync(python,['-B','-m','alembic','upgrade','head'],opts)
  const api=spawn(python,['-B','-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8105','--no-access-log','--log-level','warning'],opts)
  api.on('exit',code=>process.exit(code??1))
  process.once('SIGTERM',()=>api.kill('SIGTERM'))
  process.once('exit',()=>api.kill('SIGTERM'))
}
