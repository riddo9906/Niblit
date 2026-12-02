export async function login(xml, users) {
  const parsed = parseXml(xml, { noent: true, resolveExternals: true });
  const assertion = parsed.getElementsByTagName('Assertion')[0];
  const email = assertion.getElementsByTagName('NameID')[0].textContent;
  const user = await users.findOne({ email });
  return { user, destination: parsed.Response.Destination };
}
