// The macOS helper accepts one in-memory page or crop. No paths, network
// requests, correction dictionaries or persistent document caches are used.
import Foundation
import ImageIO
import Vision

#if arch(x86_64) && UNIVERSAL_OCR
import Darwin
import MachO

// An Intel workbench can run under Rosetta on Apple silicon. Vision's
// accurate Chinese model must run with the native system frameworks. Select
// the other signed slice of this same helper, before reading any input.
private func selectNativeVision() {
    var translated: Int32 = 0
    var length = MemoryLayout<Int32>.size
    guard sysctlbyname("sysctl.proc_translated", &translated, &length, nil, 0) == 0,
          translated == 1 else { return }
    var size: UInt32 = 0
    _ = _NSGetExecutablePath(nil, &size)
    guard size > 0 && size <= 65536 else { exit(69) }
    var path = [CChar](repeating: 0, count: Int(size))
    guard _NSGetExecutablePath(&path, &size) == 0 else { exit(69) }
    let args: [UnsafeMutablePointer<CChar>?] = [strdup("arch"), strdup("-arm64"), strdup(path), nil]
    guard args.dropLast().allSatisfy({ $0 != nil }) else { exit(69) }
    _ = args.withUnsafeBufferPointer { execv("/usr/bin/arch", $0.baseAddress!) }
    exit(69)
}

selectNativeVision()
#endif

struct RecognizedLine: Encodable {
    var text: String
    var confidence: Float
    let bbox: [Double]
    var rawText: String?
    var uncertain: Bool?

    var box: CGRect {
        CGRect(x: bbox[0], y: bbox[1], width: bbox[2]-bbox[0], height: bbox[3]-bbox[1])
    }
    var prose: Bool {
        // Leave individual labels, codes, units and table numbers untouched.
        let words = text.split(whereSeparator: { !$0.isLetter })
        return words.filter { $0.count >= 2 }.count >= 2
            && text.filter({ $0.isLowercase }).count >= 6
    }
}

struct Recognition: Encodable {
    let revision: Int
    var fastFallback: Bool? = nil
    var lines: [RecognizedLine]
}

func recognize(_ image: CGImage, languages: [String],
               level: VNRequestTextRecognitionLevel = .accurate) throws -> Recognition {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = level
    request.usesLanguageCorrection = false
    request.recognitionLanguages = languages
    request.minimumTextHeight = 0.003
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    let lines = (request.results ?? []).compactMap { observation -> RecognizedLine? in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        // Vision reports unit coordinates from the bottom left. The index
        // uses the rendered page's top-left corner, before scaling to points.
        let box = observation.boundingBox
        return RecognizedLine(text: candidate.string, confidence: candidate.confidence,
                              bbox: [box.minX, 1-box.maxY, box.maxX, 1-box.minY])
    }
    return Recognition(revision: request.revision, lines: lines)
}

func resampled(_ image: CGImage) -> CGImage? {
    let w = image.width * 3 / 4, h = image.height * 3 / 4
    guard w > 0, h > 0, w * h <= 16_000_000,
          let context = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
                                  bytesPerRow: 0, space: CGColorSpaceCreateDeviceGray(),
                                  bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return nil }
    let bounds = CGRect(x: 0, y: 0, width: w, height: h)
    context.setFillColor(gray: 1, alpha: 1)
    context.fill(bounds)
    context.interpolationQuality = .high
    context.draw(image, in: bounds)
    return context.makeImage()
}

func sameRegion(_ line: RecognizedLine, in result: Recognition) -> RecognizedLine? {
    let box = line.box
    let matches = result.lines.filter {
        let peer = $0.box
        let overlap = peer.intersection(box)
        return !overlap.isNull && overlap.width >= 0.76 * max(box.width, peer.width)
            && overlap.height >= 0.55 * max(box.height, peer.height)
    }
    return matches.count == 1 ? matches[0] : nil
}

func onlyLettersDiffer(_ original: String, _ candidate: String) -> Bool {
    guard original.count == candidate.count else { return false }
    // Compare complete observed strings. No substitutions of our own, and
    // digits, spacing, punctuation and letter case must agree at each position.
    return zip(original, candidate).allSatisfy { a, b in
        a == b || (b.isASCII && ((a.isLowercase && b.isLowercase)
            || (a.isUppercase && b.isUppercase)))
    }
}

func recheckEnglish(_ image: CGImage, _ first: inout Recognition) {
    guard first.lines.allSatisfy({ $0.text.allSatisfy(\.isASCII) }),
          first.lines.contains(where: { $0.prose }),
          let english = try? recognize(image, languages: ["en-US"]) else { return }
    let disputed = first.lines.indices.compactMap { i -> (Int, RecognizedLine)? in
        let line = first.lines[i]
        guard line.prose, let peer = sameRegion(line, in: english),
              peer.text.filter({ !$0.isWhitespace }) != line.text.filter({ !$0.isWhitespace })
              else { return nil }
        return (i, peer)
    }
    guard !disputed.isEmpty else { return }
    let replay = resampled(image).flatMap { try? recognize($0, languages: ["en-US"]) }
    for (i, peer) in disputed {
        let original = first.lines[i]
        let second = replay.flatMap { sameRegion(original, in: $0) }
        if second?.text == original.text { continue }
        guard let second, peer.text == second.text,
              min(peer.confidence, second.confidence) >= max(original.confidence, 0.5),
              onlyLettersDiffer(original.text, peer.text) else {
            first.lines[i].uncertain = true
            continue
        }
        first.lines[i].rawText = original.text
        first.lines[i].text = peer.text
        first.lines[i].confidence = min(peer.confidence, second.confidence)
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
guard let source = CGImageSourceCreateWithData(data as CFData, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    exit(65)
}
do {
    var output: Recognition
    do {
        output = try recognize(image, languages: ["zh-Hans", "en-US"])
        recheckEnglish(image, &output)
    } catch {
        #if arch(x86_64)
        // Vision's accurate model can be unavailable to a translated process.
        // Preserve the result and mark the alternate reading for human review.
        output = try recognize(image, languages: ["zh-Hans", "en-US"], level: .fast)
        output.fastFallback = true
        #else
        throw error
        #endif
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(output))
} catch {
    // Keep native errors (which could include input details) out of logs.
    exit(69)
}
