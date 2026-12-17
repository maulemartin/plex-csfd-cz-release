import AppKit
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let path = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let width = 448
let height = 100
let rgb = CGColorSpace(name: CGColorSpace.sRGB)!
let attrs: [NSAttributedString.Key: Any] = [
  .font: NSFont.systemFont(ofSize: 56, weight: .heavy), .foregroundColor: NSColor.white,
]
for tenths in 0...1000 {
    let fraction = tenths % 10
    let percent = fraction == 0 ? "\(tenths / 10)" : "\(tenths / 10),\(fraction)"
    let label = NSAttributedString(string: "ČSFD \(percent) %", attributes: attrs)
    guard let canvas = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
        bytesPerRow: 0, space: rgb, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { exit(2) }
    canvas.clear(CGRect(x:0,y:0,width:width,height:height))
    let size = label.size()
    let rounded = CGPath(roundedRect: CGRect(x:2,y:2,width:width-4,height:height-4),
                       cornerWidth:19, cornerHeight:19, transform:nil)
    canvas.setFillColor(red:0.065,green:0.05,blue:0.075,alpha:1)
    canvas.addPath(rounded)
    canvas.fillPath()
    canvas.setLineWidth(4)
    canvas.setStrokeColor(red:0.88,green:0.85,blue:0.91,alpha:1)
    canvas.addPath(rounded)
    canvas.strokePath()
    let bar = CGPath(roundedRect: CGRect(x:24,y:23,width:12,height:54),cornerWidth:6,cornerHeight:6,transform:nil)
    canvas.setFillColor(red:0.91,green:0.31,blue:0.25,alpha:1)
    canvas.addPath(bar)
    canvas.fillPath()
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(cgContext: canvas, flipped: false)
    label.draw(at: CGPoint(x: 55, y: (CGFloat(height)-size.height)/2))
    NSGraphicsContext.restoreGraphicsState()
    guard size.width <= 376, let image=canvas.makeImage(), let writer=CGImageDestinationCreateWithURL(
        path.appendingPathComponent(String(tenths)+".png") as CFURL, UTType.png.identifier as CFString, 1, nil) else { exit(3) }
    CGImageDestinationAddImage(writer,image,nil)
    guard CGImageDestinationFinalize(writer) else { exit(4) }
}
