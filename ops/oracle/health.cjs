async function check(){
  const url = "http://127.0.0.1:8080"
  const node = await fetch(url+"/health")
  const python = await fetch(url+"/api/v1/ready")
  const body = await python.json()
  if(!node.ok || !python.ok || body.database!=="ok" || body.model_mode!=="MODEL_AVAILABLE") process.exit(1)
}
check().catch(()=>process.exit(1))
