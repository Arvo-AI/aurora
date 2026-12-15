/** X-Real-IP is usable only when the deployment's ingress overwrites it. */
/** @param {Headers} headers @param {boolean} trustedIngress @returns {Record<string, string>} */
export function loginForwardingHeaders(headers, trustedIngress) {
  const address = headers.get('x-real-ip')?.trim();
  if (!trustedIngress || !address || address.length > 45 || !/^[0-9a-f:.]+$/i.test(address)) {
    return {};
  }
  return { 'X-Forwarded-For': address };
}
