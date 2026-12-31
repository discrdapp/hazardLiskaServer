// Render native Node build. Keep the managed interpreter in the deploy artifact.
if (process.env.RENDER === 'true') {
  const {execFileSync}=require('node:child_process')
  const {join}=require('node:path')
  const run=(file,args)=>execFileSync(file,args,{stdio:'inherit'})
  delete process.env.VIRTUAL_ENV
  delete process.env.UV_NO_MANAGED_PYTHON
  delete process.env.UV_PYTHON_PREFERENCE
  process.env.UV_PYTHON_DOWNLOADS='automatic'
  process.env.UV_PYTHON_INSTALL_DIR=join(__dirname,'.python')
  process.env.UV_LINK_MODE='copy'
  run('python3',['-m','pip','install','--target','.tools','--no-cache-dir','uv==0.9.18'])
  const uv=join(__dirname,'.tools/bin/uv')
  run(uv,['venv','--python','3.12','--managed-python','.blackjack-runtime'])
  run(uv,['pip','install','--python','.blackjack-runtime/bin/python','./livefelt/apps/api[postgres]'])
  // sroot/lgd-cards-gen3, AGPL-3.0. No user training data in the deployment.
  const path='livefelt/services/vision/models/lgd-gen3.onnx'
  require('node:fs').mkdirSync(require('node:path').dirname(path),{recursive:true})
  run('curl',['-fsSL','--retry','3','https://huggingface.co/sroot/lgd-cards-gen3/resolve/b2e9e89cc0138a70fc3ac5661922f99b4e3ae135/model.onnx','-o',path])
  const hash=require('node:crypto').createHash('sha256').update(require('node:fs').readFileSync(path)).digest('hex')
  if(hash!=='8b767cdfed2c8e954a9134013ac3d2f2c53be048768d559675be01277a8a8fd1') throw Error('Unexpected public model checksum')
}
