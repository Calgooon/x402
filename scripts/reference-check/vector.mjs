// The reference's multipart body (ts-stack's paymentTransport.ts, as published
// in @bsv/sdk at the pinned version) for the inputs given as JSON on stdin:
// [{ "payment": "...", "body": "<base64>" | null, "contentType": "...", "boundary": "..." }]
// Prints [{ "contentType": "...", "body": "<base64>" }] in the same order.
import { buildMultipartPayment } from '@bsv/sdk/auth/utils/paymentTransport.ts'

let input = ''
for await (const chunk of process.stdin) input += chunk
const out = JSON.parse(input).map(({ payment, body, contentType, boundary }) => {
  const payload = body == null
    ? undefined
    : { bytes: new Uint8Array(Buffer.from(body, 'base64')), contentType }
  const built = buildMultipartPayment(payment, payload, 7 * 1024 * 1024, boundary)
  return { contentType: built.contentType, body: Buffer.from(built.body).toString('base64') }
})
process.stdout.write(JSON.stringify(out))
