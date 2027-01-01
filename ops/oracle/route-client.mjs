// Prepare a reviewed Vercel release. No deploy or network calls here.
import {readFileSync,writeFileSync} from "node:fs"
import {join} from "node:path"
import {isIPv4} from "node:net"
const [dir,target,apply] = process.argv.slice(2)
if(!dir || (target!=="render" && !isIPv4(target))) throw Error("Provide client checkout and either render or a verified Oracle IPv4 address")
const host = target==="render" ? "hazardliskaserver.onrender.com" : target+".sslip.io"
const vite = join(dir,"vite.config.js")
const vercel = join(dir,"vercel.json")
const config = readFileSync(vite,"utf8")
const routes = readFileSync(vercel,"utf8")
const allowed = /hazardliskaserver[.]onrender[.]com|(?:[0-9]{1,3}[.]){4}sslip[.]io/g
if(config.match(allowed)?.length!==2 || routes.match(allowed)?.length!==1) throw Error("Unexpected production routes")
const next = config.replace(allowed,host)
const rewrite = routes.replace(allowed,host)
if(!next.includes("https://"+host) || !next.includes("wss://"+host) ||
   !JSON.parse(rewrite).rewrites.some(r=>r.destination==="https://"+host+"/api/v1/:path*")) throw Error("Route check failed")
console.log("API and WebSocket host",host)
if(apply==="--write"){
  writeFileSync(vite,next)
  writeFileSync(vercel,rewrite)
}else console.log("Dry run only")
