import { describe, expect, it } from 'vitest'
import {
  buildClientSkopeoScript,
  formatTransferBytes,
  formatTransferDuration,
  trySplitFullImageRef,
  validateImagePathInput,
  validateRegistryInput,
} from './imageTransferUtils'

describe('imageTransferUtils', () => {
  it('splits pasted full image refs with or without docker:// prefix', () => {
    expect(
      trySplitFullImageRef(
        'docker://quay.io/atlas-ci/vllm-atlas-temp:hy4-1120-a5-openeuler-44709527267-1-arm64-temp',
      ),
    ).toEqual({
      registry: 'quay.io',
      image: 'atlas-ci/vllm-atlas-temp:hy4-1120-a5-openeuler-44709527267-1-arm64-temp',
    })

    expect(
      trySplitFullImageRef(
        'swr.cn-north-12.myhuaweicloud.com/atlas_inference/vllm-ascend:hy4-a5-openeuler-20261120-temp',
      ),
    ).toEqual({
      registry: 'swr.cn-north-12.myhuaweicloud.com',
      image: 'atlas_inference/vllm-ascend:hy4-a5-openeuler-20261120-temp',
    })

    // Does not split a plain org/repo:tag without a registry hostname.
    expect(trySplitFullImageRef('atlas_inference/vllm-ascend:v1')).toBeNull()
  })

  it('validates registry domains and image paths strictly', () => {
    expect(validateRegistryInput('quay.io')).toBeNull()
    expect(validateRegistryInput('swr.cn-north-12.myhuaweicloud.com')).toBeNull()
    expect(validateRegistryInput('localhost:5000')).toBeNull()
    expect(validateRegistryInput('https://quay.io')).not.toBeNull()
    expect(validateRegistryInput('quay.io/org')).not.toBeNull()

    expect(validateImagePathInput('atlas_inference/vllm-ascend:hy4-a5-temp')).toBeNull()
    expect(validateImagePathInput(`ascend/vllm-ascend@sha256:${'a'.repeat(64)}`)).toBeNull()
    expect(validateImagePathInput('atlas_inference/vllm-ascend')).not.toBeNull()
    expect(validateImagePathInput('UPPER/repo:v1')).not.toBeNull()
  })

  it('formats sizes, durations, and reproducible skopeo scripts without secrets', () => {
    expect(formatTransferBytes(512)).toBe('512 B')
    expect(formatTransferBytes(1536 * 1024)).toBe('1.5 MiB')
    expect(formatTransferDuration(4.2)).toBe('4.2s')
    expect(formatTransferDuration(125)).toBe('2m 5s')

    const script = buildClientSkopeoScript({
      sourceRegistry: 'quay.io',
      sourceImage: 'atlas-ci/vllm-atlas-temp:tag1',
      destRegistry: 'swr.cn-north-12.myhuaweicloud.com',
      destImage: 'atlas_inference/vllm-ascend:tag2',
      copyAll: true,
      srcTlsVerify: true,
      dstTlsVerify: false,
    })
    expect(script).toContain('export SRC_REG=quay.io')
    expect(script).toContain('export DST_REG=swr.cn-north-12.myhuaweicloud.com')
    expect(script).toContain('skopeo copy --all --dest-tls-verify=false')
  })
})
