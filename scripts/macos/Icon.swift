// Render the launcher icon at each backing resolution using the workbench palette.
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let output = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let width = size * scale
        let rgb = CGColorSpaceCreateDeviceRGB()
        let context = CGContext(data: nil, width: width, height: width, bitsPerComponent: 8,
                                bytesPerRow: 0, space: rgb, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        let factor = CGFloat(width) / 100
        context.scaleBy(x: factor, y: factor)
        context.addPath(CGPath(roundedRect: CGRect(x: 9, y: 9, width: 82, height: 82),
                               cornerWidth: 19, cornerHeight: 19, transform: nil))
        context.clip()
        let colors: [CGFloat] = [0.32, 0.53, 0.99, 1, 0.14, 0.30, 0.81, 1]
        let gradient = CGGradient(colorSpace: rgb, colorComponents: colors, locations: [0, 1], count: 2)!
        context.drawLinearGradient(gradient, start: CGPoint(x: 18, y: 91), end: CGPoint(x: 82, y: 9),
                                   options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
        context.setFillColor(CGColor(gray: 1, alpha: 1))
        context.addPath(CGPath(roundedRect: CGRect(x: 28, y: 23, width: 42, height: 55),
                               cornerWidth: 5, cornerHeight: 5, transform: nil))
        context.fillPath()
        context.setLineCap(.round)
        context.setLineJoin(.round)
        context.setStrokeColor(CGColor(red: 0.18, green: 0.36, blue: 0.84, alpha: 1))
        context.setLineWidth(4)
        context.strokeLineSegments(between: [CGPoint(x: 38, y: 66), CGPoint(x: 59, y: 66),
                                              CGPoint(x: 38, y: 56), CGPoint(x: 51, y: 56)])
        context.setFillColor(CGColor(red: 0.12, green: 0.25, blue: 0.68, alpha: 1))
        context.fillEllipse(in: CGRect(x: 46, y: 18, width: 35, height: 35))
        context.setStrokeColor(CGColor(gray: 1, alpha: 1))
        context.addLines(between: [CGPoint(x: 55, y: 35), CGPoint(x: 61, y: 29), CGPoint(x: 72, y: 42)])
        context.strokePath()
        let file = "icon_\(size)x\(size)" + (scale == 2 ? "@2x" : "") + ".png"
        let destination = CGImageDestinationCreateWithURL(output.appendingPathComponent(file) as CFURL,
                                                          UTType.png.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(destination, context.makeImage()!, nil)
        precondition(CGImageDestinationFinalize(destination))
    }
}
