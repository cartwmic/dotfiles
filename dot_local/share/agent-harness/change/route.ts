// The kit accepts a protocol request on stdin or one of its printed workflow commands.
export function providerCommand(command?: string): string | undefined {
  if (command === undefined) return "protocol";
  return ["setup", "verify", "intent-packet", "review-packet", "review-check", "outcome-map"].includes(command)
    ? command : undefined;
}
