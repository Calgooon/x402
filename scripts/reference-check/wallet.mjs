// A stub BRC-100 client wallet over HTTP (the MetaNet Client's shape: POST /<method>).
// Real keys and signatures (ProtoWallet). createAction builds a real, unbroadcast
// transaction: an unproven parent paying this wallet, and the payment spending it,
// returned as Atomic BEEF. It counts createAction calls (GET /_count) and pads the
// payment with an OP_RETURN output when POST /_pad {bytes} is set (to cross the
// multipart threshold). Nothing is signed for or broadcast to any network.
import http from 'node:http'
import { ProtoWallet, PrivateKey, Transaction, LockingScript, P2PKH, Script } from '@bsv/sdk'

const port = Number(process.argv[2] ?? 18601)
const key = PrivateKey.fromRandom()
const proto = new ProtoWallet(key)
let creates = 0
let pad = 0
const actions = []

async function createAction (args) {
  creates++
  const out = args.outputs[0]
  const parent = new Transaction()
  parent.addOutput({ lockingScript: new P2PKH().lock(key.toAddress()), satoshis: out.satoshis + 1000 + pad })
  const tx = new Transaction()
  tx.addInput({ sourceTransaction: parent, sourceOutputIndex: 0, unlockingScriptTemplate: new P2PKH().unlock(key) })
  tx.addOutput({ lockingScript: LockingScript.fromHex(out.lockingScript), satoshis: out.satoshis })
  if (pad > 0) tx.addOutput({ lockingScript: new Script([{ op: 0 }, { op: 0x6a }, { op: 0x4e, data: new Array(pad).fill(7) }]), satoshis: 0 })
  await tx.sign()
  const txid = tx.id('hex')
  actions.push({ txid, satoshis: out.satoshis, status: 'nosend', outputs: [{ outputIndex: 0, satoshis: out.satoshis, lockingScript: out.lockingScript }] })
  return { txid, tx: tx.toAtomicBEEF(true) }
}

const handlers = {
  getPublicKey: a => proto.getPublicKey(a),
  createSignature: a => proto.createSignature(a),
  verifySignature: a => proto.verifySignature(a).catch(() => ({ valid: false })),
  createHmac: a => proto.createHmac(a),
  verifyHmac: a => proto.verifyHmac(a),
  createAction,
  listActions: a => ({ totalActions: actions.length, actions: actions.slice(a.offset ?? 0, (a.offset ?? 0) + (a.limit ?? 10)) }),
  internalizeAction: () => ({ accepted: true })
}

http.createServer((req, res) => {
  let body = ''
  req.on('data', c => { body += c })
  req.on('end', async () => {
    const method = req.url.slice(1)
    try {
      if (method === '_count') return res.end(JSON.stringify({ createAction: creates }))
      if (method === '_pad') { pad = JSON.parse(body).bytes; return res.end('{}') }
      const fn = handlers[method]
      if (!fn) { res.statusCode = 404; return res.end(JSON.stringify({ error: `unknown ${method}` })) }
      res.setHeader('content-type', 'application/json')
      res.end(JSON.stringify(await fn(body ? JSON.parse(body) : {})))
    } catch (e) {
      res.statusCode = 500
      res.end(JSON.stringify({ message: String(e?.message ?? e) }))
    }
  })
}).listen(port, '127.0.0.1', () => console.log(`wallet ${port}`))
