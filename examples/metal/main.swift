import Foundation
import Metal

guard let device = MTLCreateSystemDefaultDevice(),
      let queue = device.makeCommandQueue() else { fatalError("Metal unavailable") }
let source = """
#include <metal_stdlib>
using namespace metal;
kernel void squares(device float *output [[buffer(0)]], uint i [[thread_position_in_grid]]) {
    output[i] = float(i) * float(i);
}
"""
let lib = try device.makeLibrary(source: source, options: nil)
let pipeline = try device.makeComputePipelineState(function: lib.makeFunction(name: "squares")!)
let n = 1024 * 1024
let buffer = device.makeBuffer(length: n * MemoryLayout<Float>.stride, options: .storageModeShared)!
let cmd = queue.makeCommandBuffer()!
let encoder = cmd.makeComputeCommandEncoder()!
encoder.setComputePipelineState(pipeline)
encoder.setBuffer(buffer, offset: 0, index: 0)
encoder.dispatchThreadgroups(MTLSize(width: n / 128, height: 1, depth: 1),
                             threadsPerThreadgroup: MTLSize(width: 128, height: 1, depth: 1))
encoder.endEncoding()
cmd.commit()
cmd.waitUntilCompleted()
guard cmd.status == .completed else { fatalError("Metal dispatch failed") }
let values = buffer.contents().bindMemory(to: Float.self, capacity: n)
for i in 0..<n {
    precondition(values[i] == Float(i) * Float(i))
}
let report = "Verified \(n) squares on \(device.name)"
print(report)
let output = ProcessInfo.processInfo.environment["ORCHARD_OUTPUT"]!
try report.write(toFile: output + "/metal.txt", atomically: true, encoding: .utf8)
