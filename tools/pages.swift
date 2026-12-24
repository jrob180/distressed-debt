// pages <in.pdf> <outdir> <comma-separated 1-based pages>: writes p<N>.jpg and p<N>.json (text lines with boxes, 0-1, from the top left)
import Foundation
import PDFKit
import Vision
import AppKit
let a = CommandLine.arguments
guard a.count == 4, let doc = PDFDocument(url: URL(fileURLWithPath: a[1])) else { exit(2) }
print(doc.pageCount)
for n in a[3].split(separator: ",").compactMap({ Int($0) }) where n >= 1 && n <= doc.pageCount {
  let out = a[2] + "/p\(n)"
  if FileManager.default.fileExists(atPath: out + ".json") { continue }
  guard let page = doc.page(at: n - 1) else { continue }
  let b = page.bounds(for: .cropBox), rot = page.rotation % 180 != 0
  let w = rot ? b.height : b.width, h = rot ? b.width : b.height
  let img = page.thumbnail(of: NSSize(width: 1700, height: 1700 * h / w), for: .cropBox)
  guard let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff), let cg = rep.cgImage else { continue }
  let req = VNRecognizeTextRequest(); req.recognitionLevel = .accurate; req.usesLanguageCorrection = false
  try? VNImageRequestHandler(cgImage: cg).perform([req])
  let lines = (req.results ?? []).compactMap { o -> [String: Any]? in
    guard let t = o.topCandidates(1).first?.string else { return nil }
    let r = o.boundingBox
    return ["t": t, "x": r.minX, "y": 1 - r.maxY, "w": r.width, "h": r.height]
  }
  let small = page.thumbnail(of: NSSize(width: 1000, height: 1000 * h / w), for: .cropBox)
  if let s = small.tiffRepresentation, let sr = NSBitmapImageRep(data: s), let j = sr.representation(using: .jpeg, properties: [.compressionFactor: 0.55]) { try? j.write(to: URL(fileURLWithPath: out + ".jpg")) }
  try? JSONSerialization.data(withJSONObject: lines).write(to: URL(fileURLWithPath: out + ".json"))
}
