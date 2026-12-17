import AppKit

// The worker grows from a stem. The coordinator sits on a server.
let coordinator = CommandLine.arguments[2] == "coordinator"
func sprout(_ ctx: CGContext) {
  let leaf = NSBezierPath()
  leaf.move(to: NSPoint(x: 512, y: 822))
  leaf.curve(
    to: NSPoint(x: 512, y: 521), controlPoint1: NSPoint(x: 393, y: 719),
    controlPoint2: NSPoint(x: 410, y: 615))
  leaf.curve(
    to: NSPoint(x: 512, y: 822), controlPoint1: NSPoint(x: 614, y: 615),
    controlPoint2: NSPoint(x: 631, y: 719))
  leaf.fill()
  for direction: CGFloat in [-1, 1] {
    NSGraphicsContext.saveGraphicsState()
    ctx.translateBy(x: 512, y: 0)
    ctx.scaleBy(x: direction, y: 1)
    let branch = NSBezierPath()
    branch.move(to: NSPoint(x: 0, y: 389))
    branch.curve(
      to: NSPoint(x: 270, y: 617), controlPoint1: NSPoint(x: 172, y: 389),
      controlPoint2: NSPoint(x: 270, y: 463))
    branch.curve(
      to: NSPoint(x: 0, y: 389), controlPoint1: NSPoint(x: 120, y: 617),
      controlPoint2: NSPoint(x: 24, y: 550))
    branch.fill()
    NSGraphicsContext.restoreGraphicsState()
  }
}

func icon(_ size: Int, menu: Bool = false) -> Data {
  let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size, bitsPerSample: 8, samplesPerPixel: 4,
    hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
  NSGraphicsContext.saveGraphicsState()
  NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)!
  let ctx = NSGraphicsContext.current!.cgContext
  defer { NSGraphicsContext.restoreGraphicsState() }
  if menu {
    // Use a solid alpha mask so macOS can tint it for the menu bar and selection.
    let scale = CGFloat(size) / 18
    ctx.scaleBy(x: scale, y: scale)
    NSColor.black.setFill()
    NSGraphicsContext.saveGraphicsState()
    ctx.translateBy(x: 9, y: 4.5)
    ctx.scaleBy(x: 16 / 540, y: 16 / 540)
    ctx.translateBy(x: -512, y: -389)
    sprout(ctx)
    NSGraphicsContext.restoreGraphicsState()
    for x in [2.0, 12.0] {
      NSBezierPath(ovalIn: NSRect(x: x, y: 12, width: 4, height: 4)).fill()
    }
    if coordinator {
      NSBezierPath(roundedRect: NSRect(x: 1, y: 0, width: 16, height: 3), xRadius: 1, yRadius: 1)
        .fill()
      ctx.clear(CGRect(x: 13, y: 1, width: 2, height: 1))
    } else {
      NSBezierPath(roundedRect: NSRect(x: 8, y: 0, width: 2, height: 6), xRadius: 1, yRadius: 1)
        .fill()
    }
    return rep.representation(using: .png, properties: [:])!
  }
  ctx.scaleBy(x: CGFloat(size) / 1024, y: CGFloat(size) / 1024)
  let panel = NSBezierPath(
    roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824), xRadius: 185, yRadius: 185)
  NSGraphicsContext.saveGraphicsState()
  let shadow = NSShadow()
  shadow.shadowBlurRadius = 26
  shadow.shadowOffset = NSSize(width: 0, height: -18)
  shadow.shadowColor = NSColor.black.withAlphaComponent(0.3)
  shadow.set()
  NSColor.black.setFill()
  panel.fill()
  NSGraphicsContext.restoreGraphicsState()
  NSGradient(
    starting: NSColor(srgbRed: 0.04, green: 0.28, blue: 0.23, alpha: 1),
    ending: NSColor(srgbRed: 0.14, green: 0.63, blue: 0.43, alpha: 1))!.draw(in: panel, angle: 90)
  NSColor.white.withAlphaComponent(0.25).setStroke()
  panel.lineWidth = 6
  panel.stroke()
  NSColor(srgbRed: 0.94, green: 1, blue: 0.90, alpha: 1).setFill()
  sprout(ctx)
  if coordinator {
    NSBezierPath(
      roundedRect: NSRect(x: 246, y: 238, width: 532, height: 94), xRadius: 32, yRadius: 32
    ).fill()
    NSColor(srgbRed: 0.09, green: 0.40, blue: 0.32, alpha: 1).setFill()
    NSBezierPath(ovalIn: NSRect(x: 663, y: 260, width: 50, height: 50)).fill()
  } else {
    NSBezierPath(
      roundedRect: NSRect(x: 477, y: 214, width: 70, height: 216), xRadius: 35, yRadius: 35
    ).fill()
  }
  NSColor(srgbRed: 1, green: 0.63, blue: 0.29, alpha: 1).setFill()
  for x in [275, 637] { NSBezierPath(ovalIn: NSRect(x: x, y: 661, width: 112, height: 112)).fill() }
  return rep.representation(using: .png, properties: [:])!
}
for n in [16, 32, 128, 256, 512] {
  for scale in [1, 2] {
    let path = CommandLine.arguments[1] + "/icon_\(n)x\(n)" + (scale == 2 ? "@2x" : "") + ".png"
    try icon(n * scale).write(to: URL(fileURLWithPath: path))
  }
}

for scale in [1, 2] {
  let suffix = scale == 2 ? "@2x" : ""
  let path = CommandLine.arguments[3] + "/OrchardMenuTemplate" + suffix + ".png"
  try icon(18 * scale, menu: true).write(to: URL(fileURLWithPath: path))
}
