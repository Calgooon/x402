// A transport fault between the helper and a door: forwards everything, and when
// armed (POST /_arm on the control port) drops the ANSWER to the next paid request
// (one carrying x-bsv-payment or a multipart body) after the door has handled it.
// The target may be http or https.
import http from 'node:http'
import https from 'node:https'

const [listen, target, control] = [Number(process.argv[2]), process.argv[3], Number(process.argv[4])]
let armed = false
let dropped = 0

http.createServer((req, res) => {
  const chunks = []
  req.on('data', c => chunks.push(c))
  req.on('end', () => {
    const paid = 'x-bsv-payment' in req.headers || String(req.headers['content-type'] ?? '').startsWith('multipart/form-data')
    const url = new URL(req.url, target)
    const client = url.protocol === 'https:' ? https : http
    const headers = { ...req.headers, host: url.host }
    const up = client.request(url, { method: req.method, headers }, upRes => {
      const body = []
      upRes.on('data', c => body.push(c))
      upRes.on('end', () => {
        if (armed && paid) { armed = false; dropped++; return req.socket.destroy() }
        res.writeHead(upRes.statusCode, upRes.headers)
        res.end(Buffer.concat(body))
      })
    })
    up.on('error', () => req.socket.destroy())
    up.end(Buffer.concat(chunks))
  })
}).listen(listen, '127.0.0.1', () => console.log(`proxy ${listen} -> ${target}`))

http.createServer((req, res) => {
  if (req.url === '/_arm') armed = true
  res.end(JSON.stringify({ armed, dropped }))
}).listen(control, '127.0.0.1')
