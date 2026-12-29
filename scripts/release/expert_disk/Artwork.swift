// Render the two Finder canvas sizes from the same point-space artwork.
// Only the background enters the DMG. Finder draws its own three interactive icons.
import AppKit
import Foundation

let args = CommandLine.arguments
guard args.count == 3 else { fatalError("Artwork descriptor.json outputDirectory") }
struct Layout: Decodable {
    let width: Int, height: Int, size: Int
    let positions: [String:[Int]]
    let chip: String, build: String, version: String, system: String
}
let spec = try JSONDecoder().decode(Layout.self, from: Data(contentsOf:URL(fileURLWithPath:args[1])))
let folder = URL(fileURLWithPath:args[2], isDirectory:true)
let width = CGFloat(spec.width), height = CGFloat(spec.height)
let ink = rgb(0x132745), blue = rgb(0x2B55D5), secondary = rgb(0x405777)
func rgb(_ hex: Int, _ opacity: CGFloat = 1) -> NSColor {
    NSColor(srgbRed:CGFloat((hex >> 16) & 255)/255, green:CGFloat((hex >> 8) & 255)/255,
            blue:CGFloat(hex & 255)/255, alpha:opacity)
}
func rect(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) -> NSRect {
    NSRect(x:x,y:height-y-h,width:w,height:h)
}
func curve(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat, _ r: CGFloat,
           _ fill:NSColor, _ outline:NSColor?=nil) {
    let path=NSBezierPath(roundedRect:rect(x,y,w,h),xRadius:r,yRadius:r)
    fill.setFill()
    path.fill()
    if let c=outline {
        c.setStroke()
        path.lineWidth=1
        path.stroke()
    }
}
func line(_ coords: [(CGFloat,CGFloat)], _ color: NSColor, _ thickness:CGFloat) {
    let path=NSBezierPath()
    for (n,p) in coords.enumerated() {
        let pt=NSPoint(x:p.0,y:height-p.1)
        if n==0 { path.move(to:pt) } else { path.line(to:pt) }
    }
    path.lineWidth=thickness
    path.lineCapStyle = .round
    path.lineJoinStyle = .round
    color.setStroke()
    path.stroke()
}
func title(_ value:String,_ x:CGFloat,_ y:CGFloat,_ size:CGFloat,_ color:NSColor,_ weight:NSFont.Weight,
           maxWidth:CGFloat,center:Bool=false) {
    let style:[NSAttributedString.Key:Any]=[.font:NSFont.systemFont(ofSize:size,weight:weight), .foregroundColor:color]
    let s=NSAttributedString(string:value,attributes:style)
    let measured=s.size()
    precondition(measured.width <= maxWidth, value)
    s.draw(at:NSPoint(x:center ? x-measured.width/2 : x, y:height-y-measured.height/2))
}
func drawCanvas() {
    let bg=NSGradient(colors:[rgb(0xF1F6FF),rgb(0xFBFCFF),rgb(0xF6F9FF)])!
    bg.draw(in:rect(0,0,width,height),angle:122)
    // Header and architecture badge
    title("安装文档自查",35,43,27,ink,.bold,maxWidth:400)
    title("将左侧的应用拖到右侧的「应用程序」文件夹",36,80,16,secondary,.regular,maxWidth:500)
    curve(536,26,154,38,19,rgb(0xE5EDFF),rgb(0xD4E0FC))
    curve(556,38.5,13,13,3,.clear,blue)
    curve(560,42.5,5,5,1,blue)
    for a in [CGFloat(559.5),562.5,565.5] {
        line([(a,36.5),(a,38.5)],blue,1.3)
        line([(a,51.5),(a,53.5)],blue,1.3)
    }
    for a in [CGFloat(42),45,48] {
        line([(554,a),(556,a)],blue,1.3)
        line([(569,a),(571,a)],blue,1.3)
    }
    title(spec.chip,625,45,14,blue,.semibold,maxWidth:105,center:true)
    // Reserved positions for actual application and Applications shortcut
    curve(24.5,111.5,671,199,24,rgb(0xFFFFFF,0.93),rgb(0xDAE5F5))
    let cy=CGFloat(spec.positions["Applications"]![1])
    for n in 0..<4 {
        let d:CGFloat=CGFloat(n)
        curve(283+d*13,cy-2.5,5,5,2.5,rgb(0x416DF3,0.2+0.15*d))
    }
    line([(339,cy),(431,cy)],blue,4)
    line([(414,cy-16),(431,cy),(414,cy+16)],blue,4)
    // Finder presents the offline guide as a separate document.
    line([(184.5,353),(184.5,436)],rgb(0xD7E2F5),1)
    title("复制完成后，推出镜像",213,359,17,ink,.semibold,maxWidth:464)
    title("从「应用程序」打开文档自查。首次使用请先阅读左侧说明。",213,390,14,secondary,.regular,maxWidth:473)
    title("内部试用    ·    \(spec.version)  (\(spec.build))    ·    macOS \(spec.system)+",213,429,13,rgb(0x506682),.medium,maxWidth:472)
}
for scale in [1,2] {
    let bitmap=NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:spec.width*scale,pixelsHigh:spec.height*scale,
        bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
    bitmap.size=NSSize(width:width,height:height)
    let context=NSGraphicsContext(bitmapImageRep:bitmap)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current=context
    context.imageInterpolation = .high
    drawCanvas()
    NSGraphicsContext.restoreGraphicsState()
    let bytes=bitmap.representation(using:.tiff,properties:[.compressionMethod:NSBitmapImageRep.TIFFCompression.lzw.rawValue])!
    try bytes.write(to:folder.appendingPathComponent("background-\(scale)x.tiff"))
}
